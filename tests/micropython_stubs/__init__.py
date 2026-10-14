"""CPython stand-ins for the MicroPython modules the firmware imports, so
the firmware's connectivity chain runs under pytest against the test API.
Time is a fake clock: sleeps advance it without waiting, and a post that
times out advances it by the nominal timeout. Only what the firmware
touches is here."""
