"""Fan and pump speed policy, offline only. See ``podle.cooling.policy``.

Nothing in this package opens a device or sends a packet: it decides what speeds it *would* ask
for from timestamped inputs, and replays recorded traces through that decision so the control
site can show them. L-Connect still owns the real fans and pump.
"""
