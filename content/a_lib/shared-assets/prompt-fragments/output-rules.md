Output rules — common to every tool described in this prompt and every output template rendered into it:

- only tool calls declared below are valid
- tool call results are returned on the next turn
- every call is wrapped in the envelopment tag tool_calls, which carries a num_calls attribute matching its child count
- repeat all opening attributes on the matching close tag
- never write the envelopment tag in its matchable form in prose — quoting it, describing it, or showing it as an example — hyphenate the tag name as tool-calls instead
- each output template shows the concrete shape of its own calls; the rules above are not restated there