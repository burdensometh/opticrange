"""High-level facade for the bandwidth-change workflow."""

from __future__ import annotations

from typing import TYPE_CHECKING, Mapping

from .model import ResizeOutcome, ResizeRecord, ResizeRequest

if TYPE_CHECKING:
    from ..reservation.ledger import ReservationLedger


class ResizeService:
    """Submit, reopen and query bandwidth changes against a reservation ledger."""

    def __init__(self, ledger: "ReservationLedger") -> None:
        self.ledger = ledger

    def submit(self, request: ResizeRequest | Mapping[str, object]) -> ResizeOutcome:
        if isinstance(request, ResizeRequest):
            resolved = request
        else:
            resolved = ResizeRequest.from_dict(request)
        from .engine import execute_resize

        return execute_resize(self.ledger, resolved)

    def resize(
        self,
        service_id: str,
        payload_slots: int | None = None,
        *,
        guard_slots: int | None = None,
        request_id: str | None = None,
        strict: bool = False,
    ) -> ResizeOutcome:
        return self.ledger.resize_bandwidth(
            service_id,
            payload_slots,
            guard_slots=guard_slots,
            request_id=request_id,
            strict=strict,
        )

    def reopen(
        self,
        *,
        change_id: str | None = None,
        request_id: str | None = None,
        service_id: str | None = None,
        payload_slots: int | None = None,
        guard_slots: int | None = None,
        strict: bool = False,
    ) -> ResizeOutcome:
        return self.ledger.reopen_resize(
            change_id=change_id,
            request_id=request_id,
            service_id=service_id,
            payload_slots=payload_slots,
            guard_slots=guard_slots,
            strict=strict,
        )

    def records(
        self,
        service_id: str | None = None,
        *,
        status: str | None = None,
    ) -> tuple[ResizeRecord, ...]:
        return self.ledger.resize_records(service_id, status=status)

    def requests(self, service_id: str | None = None) -> tuple[dict[str, object], ...]:
        return self.ledger.resize_requests(service_id)

    def history(self):
        return self.ledger.resize_history
