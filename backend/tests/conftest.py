"""Pytest configuration and fixtures.

asyncio_mode = "auto" (pyproject.toml) runs every async test on the default
event loop, so no loop-policy fixture or @pytest.mark.asyncio is needed.
"""
