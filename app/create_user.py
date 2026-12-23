"""Create a user for Postman or another app, and print their API key.

Usage: python -m app.create_user rahul
"""

import asyncio
import sys

from app import storage
from app.auth import generate_api_key, hash_secret


async def main(name: str) -> None:
    api_key = generate_api_key()
    await storage.connect()
    try:
        user = await storage.create_api_user(name, hash_secret(api_key))
    finally:
        await storage.disconnect()
    if user is None:
        sys.exit(f"A user named {name!r} already exists.")
    print(f"Created user {user.id} ({user.name}).")
    print(f"API key: {api_key}")
    print("Copy it now. Only its hash is stored, so it cannot be shown again.")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].strip():
        sys.exit("Usage: python -m app.create_user NAME")
    asyncio.run(main(sys.argv[1].strip()))
