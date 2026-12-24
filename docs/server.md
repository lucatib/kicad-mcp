# Running the server

Smaller tool catalogue, HTTP, sign-in and access limits.

## Compact tool catalog

For a smaller initial context, append `--compact` to the server arguments
and reconnect the client. For example, use
`args = ["-m", "kicad_mcp", "--compact"]` with the project Python.
Omit the flag for the full named catalog.

Search with `search_tools(query="placement")` (ten results per page), then
pass an exact operation name as the query for its description, input schema
and channel. For example, call `kicad_read` with
`{"operation":"list_nets","arguments":{"board":"demo.kicad_pcb"}}`.
For a result marked `direct`, call the named tool with its arguments directly.

Compact mode groups client permissions by channel. A client approval for a
channel may cover every operation in that group. Use the full catalog if you
rely on per-tool restrictions. Local reads, writes and network operations
have separate channels. Python execution stays a separate tool and respects
`--no-script`. Server path restrictions still apply.

## Over HTTP

```
.venv/bin/python -m kicad_mcp --http --port 8765
```

serves streamable HTTP at `http://127.0.0.1:8765/mcp` (`--sse` for the older
SSE transport). The tools read and write files and run KiCad scripts, so it
listens on loopback unless `--host` says otherwise, and any other address
needs `--token` (or `KICAD_MCP_TOKEN`): clients then send
`Authorization: Bearer <token>`. The same settings come from
`KICAD_MCP_TRANSPORT`, `KICAD_MCP_HOST`, `KICAD_MCP_PORT` and `KICAD_MCP_PATH`.
Put it behind TLS (a reverse proxy) before it leaves the LAN.

For a shared server use OAuth 2.1, as the MCP authorization specification
describes. The server is a resource server of your authorization server
(Keycloak, Entra ID, Auth0, Okta, Authentik…):

```
.venv/bin/python -m kicad_mcp --http --host 0.0.0.0 \
    --oauth-issuer https://login.example.com/realms/eda \
    --oauth-resource https://cad.example.com/mcp --oauth-scopes kicad
```

- It publishes its Protected Resource Metadata (RFC 9728) at
  `/.well-known/oauth-protected-resource/mcp`.
- It answers unauthenticated requests with 401 and a `WWW-Authenticate`
  header naming that metadata and the scope, so MCP clients find where to sign
  in on their own.
- It accepts only tokens that the issuer signed for this server: the audience
  must be `--oauth-resource` (RFC 8707), and the token must not be expired and
  must carry the scopes.
- JWT access tokens are checked against the issuer's keys, which are
  discovered through RFC 8414 or OpenID Connect and refetched when the keys
  rotate. Opaque tokens go through introspection (RFC 7662) with
  `--oauth-client-id` and `KICAD_MCP_OAUTH_CLIENT_SECRET`.
- `--oauth-audience` accepts another audience, such as a client id, for
  servers that do not support resource indicators.
- Every option also has a `KICAD_MCP_OAUTH_*` variable.

## What clients may reach

A token or OAuth decides who gets in; these decide what they can do once in.

- `--root DIR` (repeatable, or `KICAD_MCP_ROOTS` separated by `:`, `;` on
  Windows) limits every file and folder a tool takes to those folders and what
  is below them, symlinks resolved. A path outside is refused with
  `PathOutsideRootsError`. Live PCB calls also check the open board on each
  call and require a saved PCB under one of those roots. Let active calls
  finish before switching boards. KiCad 10.0.8 matches subsequent requests
  by filename, so a switch to a same-named PCB during a call can go
  undetected. Without `--root`, tools reach whatever the server account can.
- `--require-live-placement` makes `place_footprints` require the requested
  PCB to be open in KiCad. Placement then changes the editor in one undo step
  and the operator saves it in KiCad. If the editor cannot be reached or has
  a different PCB open, the tool returns an error. For a placement-only
  session, combine this flag and `--root` with a client allow-list of
  `get_board_summary`, `list_footprints`, `list_nets`, and `place_footprints`.
  `get_board_summary` without a path returns the open PCB's full `path`, to
  confirm the board and pass to `place_footprints`.
- `run_kicad_script` runs arbitrary Python, so it is offered only over stdio
  without `--root`. `--allow-script` (or `KICAD_MCP_ENABLE_SCRIPT=1`) offers it
  over HTTP/SSE or with roots too, and the script can then open any file;
  `--no-script` (or `KICAD_MCP_ENABLE_SCRIPT=0`) withdraws it over stdio.
- Project files can carry code: a KiKit preset Python (plugin sections,
  `post.script`), ngspice commands in a `.spiceinit`, in a `.control` block
  of an included model file or in the schematic's or netlist's text (`*#` lines
  count as commands too). Over stdio they run as in KiCad. Over HTTP/SSE
  `export_manufacturing` makes no KiKit panel, and `simulate_spice` starts
  ngspice without `.spiceinit`, drops the schematic's or netlist's `.control` block and
  refuses included ones and models that start a program (`d_process`, `d_cosim`). `--trust-project-code` (or `KICAD_MCP_TRUST_PROJECT_CODE=1`) runs them over
  HTTP/SSE as over stdio. Use it only when every project a client can open
  comes from people you trust: their files can then run commands on the server.
- `check_datasheet_pins` and `read_datasheet` fetch a datasheet link only over http(s). Over
  HTTP/SSE they fetch only from public addresses, checking every redirect,
  so a client cannot make the server reach its own network. A local
  datasheet file must be under `--root`.

Over HTTP/SSE, the server prints the settings on startup. `kicad_status`
reports them under `access`. For a shared server:

```
.venv/bin/python -m kicad_mcp --http --host 0.0.0.0 --token "$TOKEN" --root /srv/eda/projects
```

Every tool carries MCP annotations (read-only, destructive, idempotent, open
world), so clients that honour them can run lookups without asking and ask
before a tool changes or removes what a design already has.
