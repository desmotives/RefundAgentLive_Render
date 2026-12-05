"""Assemble store + provider + faults + engine into one runtime object."""
import random
import time
from dataclasses import dataclass

from .engine import make_engine
from .faults import FaultInjector
from .nodes import Deps
from .payments import SimulatedPaymentProvider
from .store import Store


@dataclass
class Runtime:
    store: Store
    provider: SimulatedPaymentProvider
    faults: FaultInjector
    deps: Deps
    engine: object

    def close(self):
        self.store.close()


def build_runtime(settings, faults=None, engine_name=None, sleep=time.sleep, rng=None):
    store = Store(settings.db_path)
    faults = faults or FaultInjector()
    provider = SimulatedPaymentProvider(store, faults)
    deps = Deps(store, provider, faults, settings, sleep=sleep, rng=rng or random.Random())
    return Runtime(store, provider, faults, deps, make_engine(deps, engine_name))
