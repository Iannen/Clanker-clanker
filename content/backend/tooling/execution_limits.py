TEST_TIMEOUT_SECONDS = 10

# One bound for both ``run_tests`` routes. The tag route in
# ``ExecutorServiceImpl`` and the ``run_tests`` tool in ``mcp_hello`` run the same
# operator-configured command through ``subprocess.run`` with the same timeout,
# and the literal was restated in both modules. Neither module said which number
# was authoritative, so the number lives here and both reach it by name;
# ``mcp_hello`` imports it into its own namespace so a test patching
# ``mcp_hello.TEST_TIMEOUT_SECONDS`` still reaches the module under test.
#
# Scope: the two routes still disagree about how the command is *read* — the
# executor through an injected ``ConfigParserPort``, the tool through
# ``RuamelYamlParserAdapter`` — and that divergence stays open under I. Only the
# timeout is shared here.