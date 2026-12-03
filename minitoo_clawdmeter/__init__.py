"""minitoo-clawdmeter: Claude Code sessions & usage on a Divoom MiniToo (160x128).

No imports here on purpose: the Claude Code hook imports this package on every
tool call, so anything heavy (Pillow, the device layer) must be imported lazily
by the modules that need it.
"""

__version__ = "0.1.0"
