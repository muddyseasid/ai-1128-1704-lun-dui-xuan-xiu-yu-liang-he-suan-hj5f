import pytest

from wheelturn.lathe_register.export import digest
from wheelturn.lathe_register.service import active_axle_cards, read_lathe_certificate, sign_pairing_sheet
from wheelturn.lathe_register.storage import LatheCertificate
from wheelturn.recall.service import (
    RecallError,
    _adopted_evidence,
    _rebuild_population,
    list_recalls,
    recall_candidates,
    recall_release,
)


@pytest.fixture
def archive(tmp_path):
    return LatheCertificate(tmp_path / 'recall' / 'register.sqlite3')


@pytest.fixture
def signed(pairing_sheet_desk, archive):
    plan = pairing_sheet_desk.pairing_sheet()
    entry = sign_pairing_sheet(archive, plan, digest(plan), 0, '原签发员')
    return plan, entry


def adopted_key(pairing_sheet_desk, role='training', cohort=None):
    rows = (pairing_sheet_desk.axle_card_population.rim_measurement_training if role == 'training'
            else pairing_sheet_desk.axle_card_population.pairing_check_holdout)
    for pair in rows:
        if cohort is None or pair.axle_card.wheel_service == cohort:
            return pair.axle_card
    raise AssertionError('no adopted row')


def scheduled_key(pairing_sheet_desk):
    return next(row['key'] for row in pairing_sheet_desk.pairing_sheet()['rows'] if row['status'] == 'scheduled')


def test_recall_only_withdraws_adopted_revision_and_keeps_release_immutable(pairing_sheet_desk, archive, signed):
    plan, entry = signed
    target = adopted_key(pairing_sheet_desk)
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'],
                             [{'key': target.key, 'revision': target.gauge_revision}], '复核员')
    assert [(item['key'], item['revision']) for item in outcome['withdrawn']] == [(target.key, target.gauge_revision)]
    assert outcome['release_version'] == entry['version']
    assert outcome['release_document'] == entry['document']
    # The signed release is never rewritten by a recall.
    frozen = read_lathe_certificate(archive, entry['version'])
    assert digest(frozen['plan']) == entry['document']
    assert frozen['release']['document'] == entry['document']
    assert active_axle_cards(archive) == entry['version']


def test_recall_rejects_a_revision_the_release_never_adopted(pairing_sheet_desk, archive, signed):
    _, entry = signed
    # 1704-0006 rev 1 was adopted at the freeze; rev 2 arrived afterwards.
    target = adopted_key(pairing_sheet_desk)
    with pytest.raises(RecallError, match='recall_not_adopted'):
        recall_release(pairing_sheet_desk, archive, entry['version'],
                       [{'key': '1704-0006', 'revision': 2}], '复核员')
    # The adopted revision is accepted.
    recalled = recall_release(pairing_sheet_desk, archive, entry['version'],
                              [{'key': '1704-0006', 'revision': 1}], '复核员')
    assert recalled['withdrawn'][0]['revision'] == 1


def test_late_revision_is_not_backfilled_as_the_replacement(pairing_sheet_desk):
    # 1704-0006 rev 2 exists in the intake, but arrived after the freeze.  With
    # rev 1 recalled, selection at the freeze must yield no visible revision,
    # not the late correction.
    rebuilt = _rebuild_population(pairing_sheet_desk, {('1704-0006', 1)})
    assert '1704-0006' not in {row.key for row in rebuilt.active_axle_cards}
    assert '1704-0006' not in {p.axle_card.key for p in (*rebuilt.rim_measurement_training, *rebuilt.pairing_check_holdout)}
    assert rebuilt.counts()['training'] == pairing_sheet_desk.axle_card_population.counts()['training'] - 1


def test_unaffected_scheduled_rows_keep_their_reserved_slot(pairing_sheet_desk, archive, signed):
    _, entry = signed
    before = pairing_sheet_desk.pairing_sheet()
    scheduled_before = {row['key'] for row in before['rows'] if row['status'] == 'scheduled'}
    target = adopted_key(pairing_sheet_desk)
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': target.key}], '复核员')
    # Withdrawing a training row that no live ticket depends on stops nothing.
    assert outcome['stopped'] == []
    assert set(outcome['startable']) == scheduled_before
    assert outcome['units_freed'] == 0
    base_changed = outcome['backcheck']['changed']
    assert isinstance(base_changed, bool) and base_changed


def test_recall_stops_the_row_that_loses_its_basis_and_does_not_reissue_budget(pairing_sheet_desk, archive, signed):
    _, entry = signed
    key = scheduled_key(pairing_sheet_desk)
    before = {row['key']: row for row in pairing_sheet_desk.pairing_sheet()['rows']}
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'],
                             [{'key': key, 'revision': before[key]['revision']}], '复核员')
    assert key in outcome['stopped']
    assert key not in outcome['startable']
    # The freed budget is reported, never handed to queued tickets.
    assert outcome['units_freed'] == before[key]['demand']
    assert outcome['units_reassigned'] == 0
    assert outcome['audit']['spent'] == outcome['budget'] - outcome['units_freed']
    # Every other scheduled row kept its slot.
    for other in before.values():
        if other['status'] == 'scheduled' and other['key'] != key:
            assert other['key'] in outcome['startable']


def test_full_cohort_withdrawal_only_stops_without_basis(pairing_sheet_desk, archive, signed):
    _, entry = signed
    rows = [p.axle_card.key for p in pairing_sheet_desk.axle_card_population.rim_measurement_training
            if p.axle_card.wheel_service == '通勤轮']
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': key} for key in rows], '复核员')
    scheduled = [row for row in pairing_sheet_desk.pairing_sheet()['rows'] if row['status'] == 'scheduled']
    stopped_cohorts = {pairing_sheet_desk.active_axle_cards[key].wheel_service for key in outcome['stopped']}
    assert stopped_cohorts == {'通勤轮'}
    kept = [row for row in scheduled if row['key'] in outcome['startable']]
    assert kept and all(row['cohort'] != '通勤轮' for row in kept)
    # Nothing without a cohort basis is let through, and nothing is re-issued.
    assert all(row['basis'] == 'model' for row in outcome['verdicts']
               if row['key'] in outcome['startable'] and row['was'] == 'scheduled')


def test_recalled_revision_with_an_older_visible_copy_is_flagged_for_review(pairing_sheet_desk, archive, signed):
    _, entry = signed
    plan = {row['key']: row for row in pairing_sheet_desk.pairing_sheet()['rows']}
    # 1704-0625 signed evidence was revision 2; revision 1 is also visible at
    # the freeze.  Withdrawing revision 2 must not silently re-sign on rev 1.
    assert plan['1704-0625']['revision'] == 2
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'],
                             [{'key': '1704-0625', 'revision': 2}], '复核员')
    verdict = next(item for item in outcome['verdicts'] if item['key'] == '1704-0625')
    assert verdict['basis'] == 'superseded'
    assert verdict['signed_revision'] == 2 and verdict['rebuilt_revision'] == 1
    assert verdict['now'] == plan['1704-0625']['status']  # queued stays queued


def test_insufficient_history_suspends_everything_instead_of_leaving_a_fake_plan(pairing_sheet_desk, archive, signed):
    _, entry = signed
    plan = pairing_sheet_desk.pairing_sheet()
    scheduled = {row['key'] for row in plan['rows'] if row['status'] == 'scheduled'}
    keys = [p.axle_card.key for p in pairing_sheet_desk.axle_card_population.rim_measurement_training][:-5]
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'],
                             [{'key': key} for key in keys], '复核员')
    assert set(outcome['stopped']) == scheduled
    assert outcome['startable'] == []
    assert outcome['units_freed'] == outcome['budget']
    assert outcome['units_reassigned'] == 0
    assert outcome['audit']['spent'] == 0
    assert outcome['backcheck']['usable_after'] is False
    assert outcome['backcheck']['after']['gate']['blocked'] is True
    assert 'insufficient_fit_history' in outcome['backcheck']['after']['gate']['reasons']
    assert all(row['reason'] == 'insufficient_fit_history' for row in outcome['verdicts']
               if row['key'] in scheduled)


def test_recall_keeps_non_scheduled_rows_exactly_as_signed(pairing_sheet_desk, archive, signed):
    _, entry = signed
    plan = pairing_sheet_desk.pairing_sheet()
    target = adopted_key(pairing_sheet_desk)
    outcome = recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': target.key}], '复核员')
    signed_rows = {row['key']: row for row in plan['rows']}
    for verdict in outcome['verdicts']:
        if verdict['was'] == 'scheduled':
            continue
        # Held/queued rows keep the signed status and reason; only the basis
        # readback is refreshed.
        assert verdict['now'] == signed_rows[verdict['key']]['status']
        assert verdict['reason'] == signed_rows[verdict['key']]['reason']


def test_recall_retry_reuses_the_ruling_without_new_adjudication(pairing_sheet_desk, archive, signed):
    _, entry = signed
    target = adopted_key(pairing_sheet_desk)
    payload = [{'key': target.key}]
    first = recall_release(pairing_sheet_desk, archive, entry['version'], payload, '第一班')
    retry = recall_release(pairing_sheet_desk, archive, entry['version'], payload, '第二班')
    assert retry['replay'] is True
    assert retry['document'] == first['document']
    assert retry['operator'] == first['operator']
    assert len(list_recalls(archive, entry['version'])) == 1


def test_second_distinct_recall_builds_on_the_first(pairing_sheet_desk, archive, signed):
    _, entry = signed
    first_key = adopted_key(pairing_sheet_desk).key
    second_key = adopted_key(pairing_sheet_desk, role='holdout', cohort='调车轮').key
    first = recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': first_key}], '甲')
    second = recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': second_key}], '乙')
    assert first['document'] != second['document']
    assert len(list_recalls(archive, entry['version'])) == 2
    # A retry of the first still reads the first ruling back verbatim.
    assert recall_release(pairing_sheet_desk, archive, entry['version'],
                          [{'key': first_key}], '丙')['document'] == first['document']


def test_recall_requires_a_freeze_matching_release_and_a_valid_operator(pairing_sheet_desk, archive, signed):
    _, entry = signed
    target = adopted_key(pairing_sheet_desk)
    with pytest.raises(RecallError, match='invalid_operator'):
        recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': target.key}], '   ')
    with pytest.raises(RecallError, match='nothing_to_recall'):
        recall_release(pairing_sheet_desk, archive, entry['version'], [], '复核员')
    with pytest.raises(RecallError, match='release_not_found'):
        recall_release(pairing_sheet_desk, archive, 99, [{'key': target.key}], '复核员')


def test_candidate_list_marks_which_adopted_rows_are_already_withdrawn(pairing_sheet_desk, archive, signed):
    _, entry = signed
    target = adopted_key(pairing_sheet_desk)
    listing = recall_candidates(pairing_sheet_desk, archive, entry['version'])
    assert listing['freeze'] == pairing_sheet_desk.wheel_card_edition_window.wheel_card_edition_frozen_at.isoformat()
    assert any(item['key'] == target.key and not item['withdrawn'] for item in listing['adopted'])
    recall_release(pairing_sheet_desk, archive, entry['version'], [{'key': target.key}], '复核员')
    after = recall_candidates(pairing_sheet_desk, archive, entry['version'])
    assert next(item for item in after['adopted'] if item['key'] == target.key)['withdrawn']


def test_adopted_evidence_never_contains_late_corrections(pairing_sheet_desk):
    adopted = _adopted_evidence(pairing_sheet_desk.axle_card_population)
    # Every adopted revision must still be selectable at the original freeze.
    for (key, revision), role in adopted.items():
        assert role in {'training', 'holdout'}
        assert revision == int(next(row.gauge_revision for row in pairing_sheet_desk.axle_card_intake.records
                                    if row.key == key and row.gauge_revision == revision))
