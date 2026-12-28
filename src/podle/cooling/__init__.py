"""Fan and pump speed control, not live yet. See ``docs/cooling.md``.

``policy`` decides speeds from timestamped inputs, ``replay`` runs recorded traces through it, and
``loop`` runs it once a second as a dry run. Nothing in this package opens a device, and a real run
is refused until a supervised capture is approved. L-Connect still owns the real fans and pump.
"""
