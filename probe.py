"""Compatible entry point for python probe.py and the Docker image."""

import asyncio

from flower_probe.app import Service


if __name__ == "__main__":
    asyncio.run(Service().run())
