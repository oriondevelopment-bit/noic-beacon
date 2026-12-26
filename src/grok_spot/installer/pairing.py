"""6-character NOIC Survival app pairing (optional $19.99/yr noic-core upgrade).

Stubbed cleanly: this public repo does not ship ``noic-core``. The GUI shows a
device code and a status the phone app can poll at ``/api/beacon/device-code``.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass
from typing import Any

# Crockford-ish: no 0/O, 1/I/L to keep phone typing beginner-proof.
DEVICE_CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
UPGRADE_PRICE = "$19.99/yr"
UPGRADE_PRODUCT = "noic-core"

STATUSES = ("unpaired", "waiting", "paired", "unavailable")


@dataclass
class PairingState:
    code: str
    status: str = "unpaired"
    stub: bool = True
    price: str = UPGRADE_PRICE
    product: str = UPGRADE_PRODUCT
    features: tuple[str, ...] = ("PQE", "LoRa/BLE mesh sidecar")
    message: str = (
        "Enter this 6-character code in the NOIC Survival phone app to unlock "
        "the proprietary noic-core PQE & LoRa/BLE mesh sidecar. Optional — "
        "NOIC Beacon voice works without it."
    )

    def as_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["features"] = list(self.features)
        payload["upgrade"] = {
            "price": self.price,
            "product": self.product,
            "features": list(self.features),
        }
        return payload


def generate_device_code(rng: secrets.SystemRandom | None = None) -> str:
    pick = rng or secrets.SystemRandom()
    return "".join(pick.choice(DEVICE_CODE_ALPHABET) for _ in range(CODE_LENGTH))


def new_pairing() -> PairingState:
    return PairingState(code=generate_device_code())


def apply_status(state: PairingState, status: str) -> PairingState:
    if status not in STATUSES:
        raise ValueError(f"Unknown pairing status '{status}'")
    state.status = status
    if status == "unavailable":
        state.message = "noic-core is not installed on this unit (expected in the public repo)."
    elif status == "paired":
        state.message = "Phone app linked. The noic-core sidecar can start when installed."
    elif status == "waiting":
        state.message = "Waiting for the NOIC Survival app to confirm this code…"
    return state
