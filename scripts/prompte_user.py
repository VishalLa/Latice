from __future__ import annotations

import sys

from service.client import call_service


def promote(identifier: str, role: str) -> bool:
    return call_service("admin.promote_user", identifier=identifier, role=role)


if __name__ == "__main__":
	if len(sys.argv) != 3:
		print("Usage: python prompte_user.py <email-or-user-id> <admin|test>")
		sys.exit(1)

	role = sys.argv[2].lower()
	if role not in {"admin", "test"}:
		print("Role must be 'admin' or 'test'.")
		sys.exit(1)

	sys.exit(0 if promote(sys.argv[1], role) else 1)
