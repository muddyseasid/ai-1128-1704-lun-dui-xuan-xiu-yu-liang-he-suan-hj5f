from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RecallWithdrawal:
    key: str
    gauge_revision: int
    role: str | None
    state: str
    reason: str


@dataclass(frozen=True, slots=True)
class RecallVerdict:
    key: str
    was: str
    now: str
    reason: str
    basis: str
    signed_revision: int | None
    rebuilt_revision: int | None = None

    def serialize(self):
        return {'key': self.key, 'was': self.was, 'now': self.now, 'reason': self.reason,
                'basis': self.basis, 'signed_revision': self.signed_revision,
                'rebuilt_revision': self.rebuilt_revision}


@dataclass(frozen=True, slots=True)
class RecallOutcome:
    release_version: int
    release_document: str
    freeze: str
    withdrawn: tuple[RecallWithdrawal, ...]
    verdicts: tuple[RecallVerdict, ...]
    recheck_before: dict
    recheck_after: dict
    backcheck_changed: bool
    backcheck_usable_before: bool
    backcheck_usable_after: bool
    budget: int
    units_freed: int
    units_reassigned: int
    document: str
    recall_id: str

    def serialize(self):
        return {
            'release_version': self.release_version,
            'release_document': self.release_document,
            'freeze': self.freeze,
            'withdrawn': [
                {'key': item.key, 'revision': item.gauge_revision, 'role': item.role,
                 'state': item.state, 'reason': item.reason}
                for item in self.withdrawn
            ],
            'verdicts': [item.serialize() for item in self.verdicts],
            'backcheck': {'before': self.recheck_before, 'after': self.recheck_after,
                          'changed': self.backcheck_changed,
                          'usable_before': self.backcheck_usable_before,
                          'usable_after': self.backcheck_usable_after},
            'budget': self.budget, 'units_freed': self.units_freed, 'units_reassigned': self.units_reassigned,
            'document': self.document, 'recall_id': self.recall_id,
            'stops_only_without_basis': True,
            'units_not_reissued': True,
            'release_immutable': True,
        }
