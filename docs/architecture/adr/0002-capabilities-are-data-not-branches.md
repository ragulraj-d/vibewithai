# 2. Capabilities are data, not branches

**Status:** Accepted · **Since:** 1.0.0

**Decision.** Tasks declare what they support as a `Capabilities` set. The engine
reads that set. Nothing in the engine mentions a command by name.

**Why.** The alternative — `if name == "check": ...` — means every new command is
an engine change, and every engine change risks every command. Twenty commands
sharing one pipeline only works if the pipeline cannot tell them apart.

**Consequence.** A plugin can add a command without touching the engine, because
a command *is* its declaration. `capabilities.supports_streaming` decides whether
streaming is allowed; `capabilities.needs_ai` decides whether a provider is
consulted.
