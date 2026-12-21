from __future__ import annotations

from ..broker.gateway import BrokerGateway
from ..core.store import Repository


class PortfolioSyncService:
    """Persists broker-observed account and position state."""

    def __init__(self, store: Repository, broker: BrokerGateway):
        self.store = store
        self.broker = broker

    async def sync(self) -> dict:
        account = await self.broker.get_account()
        positions = await self.broker.get_positions()
        saved_account = self.store.save_account_state(account)
        from ..strategies.sleeves import baseline, lock

        with lock(self.store):
            if self.store.list_positions():
                baseline(self.store)
            seen = {p.symbol for p in positions}
            for old in self.store.list_positions():
                if old.symbol not in seen and old.quantity:
                    self.store.save_position(old.model_copy(update={"quantity": 0.0}))
            saved_positions = [
                self.store.save_position(position) for position in positions
            ]
            baseline(self.store)
        self.store.audit(
            "portfolio_synced",
            buying_power=saved_account.buying_power,
            cash=saved_account.cash,
            equity=saved_account.equity,
            position_count=len(saved_positions),
        )
        from ..ops.automation import check_equity

        check_equity(self.store, self.broker)
        return {
            "account": saved_account,
            "positions": saved_positions,
            "position_count": len(saved_positions),
        }
