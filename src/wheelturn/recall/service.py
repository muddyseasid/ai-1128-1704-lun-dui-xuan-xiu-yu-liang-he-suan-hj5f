"""Deterministic recall of adopted measurements from an immutable release.

Recall re-runs revision selection at the *original* freeze point on the intake
records minus the recalled revisions.  That has three consequences the
business relies on:

* only the revision the original release adopted is withdrawn -- an older
  revision still visible at the freeze may take its place, and if it does the
  affected row is stopped rather than silently re-signed on the new revision;
* a later correction that arrived after the freeze can never be backfilled as
  the recalled row's replacement;
* the signed plan is never re-ranked.  Scheduled rows that keep their own
  signature basis keep their slots; a ticket that loses that basis is
  suspended, and the budget/channels it freed are reported as unused, not
  re-issued.

A recall ruling is immutable.  Retrying the same request reads the original
ruling back (``replay=true``); a different request on the same release builds
on the union of earlier withdrawals for that release.
"""

import json
import sqlite3
from datetime import datetime, timezone

from ..axle_pairing.domain import pairing_sheet_protected_units
from ..gauge_stamps.service import reconstruct_axle_card_history
from ..lathe_register.contracts import PublishError
from ..lathe_register.export import canonical, digest
from ..lathe_register.service import read_lathe_certificate
from ..machining_replay.service import (
    lathe_certificate_eligibility,
    replay_pairing_sheet,
    review_rim_measurement,
)
from ..margin_ridge.service import estimate_axle_card, fit
from ..settings import MIN_GROUP
from .contracts import RecallOutcome, RecallVerdict, RecallWithdrawal

RECALL_HEAD = 'recall_id, version, document, created_at'


class RecallError(PublishError):
    pass


def _now():
    return datetime.now(timezone.utc).isoformat()


def _field(item, *names):
    for name in names:
        if isinstance(item, dict) and name in item:
            return item[name]
        if not isinstance(item, dict) and hasattr(item, name):
            return getattr(item, name)
    return None


def _normalized_measurements(measurements):
    requested = []
    seen = set()
    for item in measurements:
        key = str(_field(item, 'key', 'wheelset_card')).strip()
        raw_revision = _field(item, 'revision', 'gauge_revision')
        if not key or len(key) > 48 or any(ch in key for ch in '\r\n\t'):
            raise RecallError('invalid_recall_measurement')
        revision = None if raw_revision in (None, '') else int(raw_revision)
        if revision is not None and revision < 1:
            raise RecallError('invalid_recall_revision')
        if (key, revision) in seen:
            continue
        seen.add((key, revision))
        requested.append((key, revision))
    if not requested:
        raise RecallError('nothing_to_recall')
    return tuple(sorted(requested, key=lambda pair: (pair[0], pair[1] or 0)))


def _adopted_evidence(population):
    """Map (key, revision) to the role the original freeze adopted it under."""
    adopted = {}
    for role, rows in (('training', population.rim_measurement_training),
                       ('holdout', population.pairing_check_holdout)):
        for pair in rows:
            adopted[(pair.axle_card.key, pair.axle_card.gauge_revision)] = role
    return adopted


def _recall_id(version, withdrawn):
    return digest({'release_version': version,
                   'withdrawn': [[key, revision] for key, revision in withdrawn]})


def _read_stored(archive, recall_id):
    with archive.connection() as database:
        row = database.execute(
            f'SELECT {RECALL_HEAD}, body FROM recalls WHERE recall_id = ?', (recall_id,)
        ).fetchone()
    if row is None:
        return None
    stored = json.loads(row['body'])
    claimed = stored.pop('document', None)
    if claimed != row['document'] or digest(stored) != row['document']:
        raise RecallError('recall_checksum_disagreement')
    stored['document'] = row['document']
    stored['recall_id'] = row['recall_id']
    stored['release_version'] = row['version']
    stored['recalled_at'] = row['created_at']
    return stored


def list_recalls(archive, version, limit=30):
    if not 1 <= limit <= 100:
        raise RecallError('invalid_recall_window')
    with archive.connection() as database:
        rows = database.execute(
            f'SELECT {RECALL_HEAD}, body FROM recalls WHERE version = ? '
            'ORDER BY created_at DESC, recall_id DESC LIMIT ?',
            (version, limit),
        ).fetchall()
    result = []
    for row in rows:
        stored = json.loads(row['body'])
        result.append({'recall_id': row['recall_id'], 'release_version': row['version'],
                       'document': row['document'], 'recalled_at': row['created_at'],
                       'withdrawn': stored.get('withdrawn', []),
                       'stopped': stored.get('stopped', []),
                       'startable': stored.get('startable', [])})
    return result


def _accumulated_withdrawn(archive, version):
    with archive.connection() as database:
        rows = database.execute('SELECT body FROM recalls WHERE version = ?', (version,)).fetchall()
    accumulated = set()
    for row in rows:
        for item in json.loads(row['body']).get('withdrawn', []):
            accumulated.add((item['key'], int(item['revision'])))
    return accumulated


def _audit_channels(capacity, scheduled_rows):
    used = [0, 0, 0]
    spent = 0
    for row in scheduled_rows:
        spent += int(row['demand'])
        for index, cost in enumerate(row['costs']):
            used[index] += int(cost)
    reserved = list(pairing_sheet_protected_units(capacity))
    opening = list(capacity.pairing_sheet_channels)
    remaining = [opened - debit - hold for opened, debit, hold in zip(opening, used, reserved, strict=True)]
    if any(value < 0 for value in remaining):
        raise RecallError('recall_channel_overflow')
    return {'spent': spent, 'unused': capacity.total - spent, 'channels_used': tuple(used),
            'channels_remaining': tuple(remaining), 'reserved': tuple(reserved), 'opening': tuple(opening)}


def _rebuild_population(pairing_sheet_desk, withdrawn_evidence):
    """Re-run selection at the original freeze with the recalled rows removed."""
    kept = tuple(record for record in pairing_sheet_desk.axle_card_intake.records
                 if (record.key, record.gauge_revision) not in withdrawn_evidence)
    return reconstruct_axle_card_history(kept, pairing_sheet_desk.lathe_gauges,
                                         pairing_sheet_desk.wheel_card_edition_window)


def _resolve_requested(pairing_sheet_desk, signed_plan, requested):
    """Resolve each request to the revision the original release adopted."""
    adopted = _adopted_evidence(pairing_sheet_desk.axle_card_population)
    signed_revisions = {row['key']: int(row['revision']) for row in signed_plan['rows']}
    resolved = []
    for key, revision in requested:
        adopted_revision = next((value for (item_key, value) in adopted if item_key == key), None)
        if adopted_revision is None:
            adopted_revision = signed_revisions.get(key)
        if adopted_revision is None:
            raise RecallError(f'recall_not_adopted:{key}')
        # The release adopted exactly one revision per ticket.  A later
        # correction must not be recalled as if it were the signed evidence.
        if revision is not None and revision != adopted_revision:
            raise RecallError(f'recall_not_adopted:{key}@{revision}')
        resolved.append((key, adopted_revision))
    return tuple(sorted(set(resolved)))


def recall_candidates(pairing_sheet_desk, archive, version):
    """Read back which measurement revisions the original release adopted."""
    release = read_lathe_certificate(archive, version)
    if release is None:
        raise RecallError('release_not_found')
    already = _accumulated_withdrawn(archive, version)
    population = pairing_sheet_desk.axle_card_population
    rows = []
    for role, items in (('training', population.rim_measurement_training),
                        ('holdout', population.pairing_check_holdout)):
        for pair in items:
            key, revision = pair.axle_card.key, pair.axle_card.gauge_revision
            rows.append({'key': key, 'revision': revision, 'role': role,
                         'withdrawn': (key, revision) in already})
    signed = [{'key': row['key'], 'revision': int(row['revision']), 'role': 'signed_plan',
               'status': row['status'], 'withdrawn': (row['key'], int(row['revision'])) in already}
              for row in release['plan']['rows']]
    return {'release_version': version, 'freeze': release['plan']['freeze'],
            'adopted': rows, 'signed': signed}


def _verdict(item, was, now, reason, basis, signed_revision, rebuilt_revision):
    return RecallVerdict(item, was, now, reason, basis, signed_revision, rebuilt_revision)


def recall_release(pairing_sheet_desk, archive, version, measurements, operator, note=''):
    """Recall adopted measurement revisions from a signed release.

    Returns the persisted recall verdict.  Repeating the same request returns
    the original verdict with ``replay`` set instead of creating a new ruling.
    """
    operator = (operator or '').strip()
    if not operator or len(operator) > 40 or not operator.isprintable():
        raise RecallError('invalid_operator')
    release = read_lathe_certificate(archive, version)
    if release is None:
        raise RecallError('release_not_found')
    release_document = release['release']['document']
    signed_plan = release['plan']
    budget = int(signed_plan['budget'])
    original_freeze = signed_plan['freeze']
    if original_freeze != pairing_sheet_desk.wheel_card_edition_window.wheel_card_edition_frozen_at.isoformat():
        # Rebuilding under a different freeze would silently mix time points.
        raise RecallError('release_freeze_mismatch')

    requested = _normalized_measurements(measurements)
    resolved = _resolve_requested(pairing_sheet_desk, signed_plan, requested)
    recall_id = _recall_id(version, resolved)
    stored = _read_stored(archive, recall_id)
    if stored is not None:
        return stored | {'replay': True}

    population = pairing_sheet_desk.axle_card_population
    adopted = _adopted_evidence(population)
    # Cumulative: a second distinct recall on the same release keeps the first
    # one's withdrawn rows out as well.
    withdrawn_evidence = _accumulated_withdrawn(archive, version) | set(resolved)
    rebuilt_population = _rebuild_population(pairing_sheet_desk, withdrawn_evidence)
    rebuilt_active = {row.key: row for row in rebuilt_population.active_axle_cards}

    withdrawals = []
    for key, revision in resolved:
        role = adopted.get((key, revision))
        withdrawals.append(RecallWithdrawal(
            key, revision, role or 'signed_plan', 'withdrawn',
            'adopted_measurement_recalled' if role else 'signed_measurement_recalled'))

    training = rebuilt_population.rim_measurement_training
    holdout = rebuilt_population.pairing_check_holdout
    # Refit strictly on the evidence visible at the original freeze.  Late
    # revisions stay invisible because selection was re-run at that freeze.
    if len(training) < 24:
        # Withdrawing the erroneous rows may leave too little history to fit.
        # That is still a valid ruling: nothing can be re-signed, so every
        # scheduled row loses its basis and is suspended.  Refusing here would
        # leave the faulty plan looking valid.
        rebuilt_model, rebuilt_report = None, None
        rebuilt_report_view = {'overall': {'count': len(holdout), 'model_loss': None,
                                           'baseline_loss': None, 'signed_error': None,
                                           'residual_band': None},
                               'groups': {}, 'reliability': [], 'usable': False,
                               'reason': 'insufficient_fit_history', 'metric': 'MAE'}
        gate_before = lathe_certificate_eligibility(pairing_sheet_desk.pairing_check_report)
        gate_after = {'blocked': True, 'reasons': ['insufficient_fit_history'], 'metric': 'MAE',
                      'count': len(holdout), 'model_loss': None, 'baseline_loss': None}
    else:
        rebuilt_model = fit(training)
        rebuilt_report = replay_pairing_sheet(rebuilt_model, holdout)
        rebuilt_report_view = rebuilt_report.serialize()
        gate_before = lathe_certificate_eligibility(pairing_sheet_desk.pairing_check_report)
        gate_after = lathe_certificate_eligibility(rebuilt_report)

    verdicts = []
    still_scheduled = []
    stopped = []
    startable = []
    for row in signed_plan['rows']:
        key = row['key']
        signed_revision = int(row['revision'])
        was = row['status']
        original_reason = row.get('reason', 'unchanged')
        rebuilt_ticket = rebuilt_active.get(key)
        if rebuilt_ticket is None:
            # No measurement remains visible at the freeze.  Only a scheduled
            # row is "stopped"; a queued/held row stays as signed, with the
            # missing basis recorded for readback.
            now = 'stopped' if was == 'scheduled' else was
            reason = 'measurement_recalled' if was == 'scheduled' else original_reason
            verdicts.append(_verdict(key, was, now, reason, 'missing', signed_revision, None))
            if was == 'scheduled':
                stopped.append(key)
            continue
        if rebuilt_ticket.gauge_revision != signed_revision:
            # An older revision became visible instead of the cited one.  A
            # scheduled row must be re-adjudicated rather than silently
            # re-signed on the substitute revision.
            now = 'stopped' if was == 'scheduled' else was
            reason = 'measurement_revision_changed' if was == 'scheduled' else original_reason
            verdicts.append(_verdict(key, was, now, reason, 'superseded', signed_revision,
                                     rebuilt_ticket.gauge_revision))
            if was == 'scheduled':
                stopped.append(key)
            continue
        estimate = estimate_axle_card(rebuilt_model, rebuilt_ticket) if rebuilt_model is not None else None
        review = review_rim_measurement(rebuilt_ticket, estimate, rebuilt_report) if rebuilt_model is not None else None
        group = rebuilt_report.groups.get(rebuilt_ticket.wheel_service) if rebuilt_report is not None else None
        missing = (rebuilt_model is None or review.requires_review
                   or group is None or group.count < MIN_GROUP)
        basis = ('missing' if missing
                 else 'historical_baseline' if review.fallback else 'model')
        if was != 'scheduled':
            # Recall only re-adjudicates the signed dispatch.  Held and queued
            # rows keep their signed status and reason; the refreshed basis is
            # exposed for readback only.
            verdicts.append(_verdict(key, was, was, original_reason, basis,
                                     signed_revision, rebuilt_ticket.gauge_revision))
            continue
        if missing:
            reason = (review.fallback if review is not None and review.requires_review and review.fallback
                      else 'insufficient_fit_history' if rebuilt_model is None
                      else 'cohort_support_incomplete')
            verdicts.append(_verdict(key, was, 'stopped', reason, 'missing', signed_revision,
                                     rebuilt_ticket.gauge_revision))
            stopped.append(key)
            continue
        # Still has a signature basis.  Keep the reserved slot even though a
        # refreshed ranking might order the tickets differently: re-ranking
        # here could displace a reserved same-axle counterpart slot.
        verdicts.append(_verdict(key, was, was, original_reason, basis,
                                 signed_revision, rebuilt_ticket.gauge_revision))
        still_scheduled.append(row)
        startable.append(key)

    original_scheduled = [row for row in signed_plan['rows'] if row['status'] == 'scheduled']
    original_spent = sum(int(row['demand']) for row in original_scheduled)
    capacity = pairing_sheet_desk.pairing_sheet_capacity(budget)
    audit = _audit_channels(capacity, still_scheduled)
    units_freed = original_spent - audit['spent']
    if units_freed < 0:
        raise RecallError('recall_increased_demand')
    # A recall may only remove assignments, never add or move them.
    if {row['key'] for row in still_scheduled} - {row['key'] for row in original_scheduled}:
        raise RecallError('recall_would_reassign')

    before_view = pairing_sheet_desk.pairing_check_report.serialize()
    changed = before_view != rebuilt_report_view

    outcome = RecallOutcome(
        release_version=version,
        release_document=release_document,
        freeze=original_freeze,
        withdrawn=tuple(withdrawals),
        verdicts=tuple(verdicts),
        recheck_before={**before_view, 'gate': gate_before},
        recheck_after={**rebuilt_report_view, 'gate': gate_after},
        backcheck_changed=changed,
        backcheck_usable_before=pairing_sheet_desk.pairing_check_report.usable,
        backcheck_usable_after=rebuilt_report.usable if rebuilt_report is not None else False,
        budget=budget,
        units_freed=units_freed,
        units_reassigned=0,
        document='',
        recall_id=recall_id,
    )
    body = {
        **outcome.serialize(),
        'stopped': stopped,
        'startable': startable,
        'audit': audit,
        'note': note.strip()[:200],
        'operator': operator,
    }
    body.pop('document', None)
    document = digest(body)
    body['document'] = document
    # Immutable ruling: the first successful recall for this exact request is
    # the one of record.  Retries (including a concurrent double submit) read
    # it back instead of re-adjudicating.
    inserted = False
    try:
        with archive.transaction() as database:
            existing = database.execute(
                'SELECT recall_id FROM recalls WHERE recall_id = ?', (recall_id,)).fetchone()
            if existing is None:
                database.execute(
                    'INSERT INTO recalls (recall_id, version, document, body, created_at) '
                    'VALUES (?, ?, ?, ?, ?)',
                    (recall_id, version, document, canonical(body), _now()),
                )
                inserted = True
    except sqlite3.IntegrityError:
        inserted = False
    return _read_stored(archive, recall_id) | {'replay': not inserted}
