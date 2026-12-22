# Interactive panels

Some MCP servers can show a small app with a tool's result: a chart, a form, a
board. Cerberus shows it in the chat, under the tool call. This is the
[MCP Apps](https://github.com/modelcontextprotocol/ext-apps) standard.

To try it, add this server where you add MCP servers, then ask for a budget:

- Command: `npx`
- Arguments: `-y @modelcontextprotocol/server-budget-allocator --stdio`

## What a panel can do

| It wants to… | What happens |
|---|---|
| Use one of its own server's read-only tools | Runs |
| Use one of its own server's other tools | You see the call and choose **Run** or **Not now** |
| Open a link | You see the address and choose |
| Write in the chat | You choose, and the text goes in your message box, unsent |
| Reach the internet | Only public HTTPS addresses its server listed |
| Reach your computer, home network or Cerberus | Blocked |
| Read the chat, your cookies or another panel | Blocked: it runs in a frame with an origin of its own |

A tool counts as read-only when its server says so, or by its name when the
server doesn't say, as in the rest of Cerberus.

Panels come back when you reopen a chat. Cerberus keeps the newest 300 in
`data/mcp_panels/`.

## For people writing servers

Supported: `ui/initialize`, `tool-input`, `tool-result`, `size-changed`,
`tools/call`, `resources/read`, `ui/open-link`, `ui/message` (text) and `ping`.

Not supported yet: full-screen, model context updates, nested frames, camera and
microphone, file downloads. The frame has no storage (`localStorage` throws).
