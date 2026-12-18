# lima-bridge

The `browser-bridge` CLI connects a **Lima Linux guest** to its **macOS host** through a forwarded Unix socket:

- open URLs in the **macOS default browser**,
- open or reveal host files and directories in **Finder**, and open them in **VS Code**,
- read and write **secrets in a dedicated macOS keychain**, including a **`keyring` backend** for the guest.

Pure Python standard library. No TCP ports, additional Python packages, or guest-side service. (The optional keyring backend needs the `keyring` package in the guest, nothing else.)

## Install via mise (macOS and Linux)

Requires mise 2026.11+ and Python 3.10+.

**Run the same command on both the macOS host and the Lima Linux guest:**

~~~sh
mise use -g \
  --tool-option url=https://raw.githubusercontent.com/sphr2k/lima-bridge/v0.6.2/bin/browser-bridge \
  --tool-option bin=browser-bridge \
  --tool-option checksum=sha256:754d31e201dd9d17c26756d1ef0b6521b79f9eca21df2c880289fcb4ca7cb451 \
  http:browser-bridge@0.6.2

mise exec -- browser-bridge --version
~~~

This **installs and pins the tool globally** in your existing mise config. No clone, Homebrew tap or manual copying is needed. The HTTP backend installs the published single-file Python executable, verified by SHA-256.

If you prefer declarative TOML, the same pinned definition is in [mise.toml](mise.toml). Merge the tool section into your global ~/.config/mise/config.toml and run mise install. Do not replace the rest of your existing config.

## macOS host: launchd managed by mise

The host needs a background listener. Add the following **only on macOS** to your global ~/.config/mise/config.toml (already included as a reusable example in [mise.toml](mise.toml)):

~~~toml
[bootstrap.macos.launchd.agents.browser-bridge]
program = "~/.local/bin/mise"
args = ["exec", "--", "browser-bridge", "serve"]
run_at_load = true
keep_alive = true
~~~

Change program to the stable absolute path from command -v mise if yours is not ~/.local/bin/mise. Avoid a dynamically generated shell shim. Then apply the LaunchAgent as your normal macOS user:

~~~sh
mise bootstrap macos launchd-agents apply --dry-run
mise bootstrap macos launchd-agents apply --yes
mise bootstrap macos launchd-agents status
~~~

Mise creates ~/Library/LaunchAgents/dev.mise.browser-bridge.plist. The listener starts at login and restarts when necessary. The socket is ~/.lima/browser-bridge.sock (mode 0600). Install with mise use -g first; launchd should not be started before the tool is present.

### Upgrading

A running listener keeps the old code until it is restarted. After you change the pinned version, run on the Mac:

~~~sh
mise bootstrap          # installs the pinned tool, applies the agent and restarts it
# or only: mise install && browser-bridge restart
~~~

`browser-bridge restart` runs `launchctl kickstart -k gui/$UID/dev.mise.browser-bridge` (override with `--label`); if the agent is not loaded it only tells you how to load it. The `bootstrap` task in [mise.toml](mise.toml) calls it, so `mise bootstrap` always ends with a listener on the pinned version.

### Checking client and server versions

~~~sh
browser-bridge status      # in Lima: "client 0.6.2, server 0.6.2"; exit 1 if they differ
~~~

The listener also logs its version at startup. A listener older than 0.4.1 cannot answer; `status` then reports it as outdated.

Secret handling is configured with extra `serve` arguments, see [Secrets](#secrets-in-a-dedicated-macos-keychain).

## Lima: connect the guest to the macOS socket

On macOS, add the following to your existing Lima instance config via limactl edit <instance-name>. If portForwards already exists, append the entry instead of replacing the array:

~~~yaml
portForwards:
  - guestSocket: "{{.Home}}/.lima-browser-bridge.sock"
    hostSocket: "{{.Home}}/.lima/browser-bridge.sock"
    reverse: true
~~~

Restart the VM after changing its config. reverse: true forwards a guest Unix socket into the macOS host socket; there is no TCP listener and no additional proxy required.

## Lima Linux guest: optional one-command mise bootstrap

After configuring the Lima socket forwarding above, **run inside the Linux guest**:

~~~sh
mise bootstrap \
  --from https://github.com/sphr2k/lima-bridge.git \
  -E lima --only tools,dotfiles,task --yes
~~~

This reads the optional [mise.lima.toml](mise.lima.toml) module and performs all Linux client setup with mise:

- Installs and pins browser-bridge globally via mise use -g, including its SHA-256 checksum.
- Sets the global mise environment variable BROWSER=browser-bridge.
- Deploys an executable ~/.local/bin/xdg-open wrapper through mise dotfiles that calls mise exec -- browser-bridge.
- Deploys the same wrapper as ~/.local/bin/open for non-fish callers (bash, zsh, scripts).
- Deploys ~/.config/fish/conf.d/lima-bridge.fish, which claims fish's built-in `open` function for browser-bridge (see "fish: claiming open and ofd" below).
- All three dotfile entries set create_if_missing = true, following the existing xdg-open pattern. Note that current mise versions deploy inline dotfile content over pre-existing files at the target path regardless, so inspect those three paths before re-running the bootstrap on a machine where you customized them.
- Installs the optional keyring backend (`browser-bridge keyring install`, see below). It never overwrites an existing keyring config.

It intentionally **does not start a Linux service**. Lima supplies the guest socket, and the macOS launchd service handles each request.

Check that ~/.local/bin occurs before /usr/bin on PATH:

~~~sh
mise exec -- browser-bridge --version
command -v xdg-open
xdg-open https://github.com/login/device
~~~

The desired xdg-open path is ~/.local/bin/xdg-open. If it is not on PATH, add ~/.local/bin to your shell startup config. BROWSER is exported by an activated mise shell (or when launching programs via mise exec); otherwise export BROWSER=browser-bridge yourself.

**Alternatively, install without the optional bootstrap:** use the mise use -g command from the first section and follow the manual setup below.

## Lima Linux guest: manual setup (alternative)

After running the same mise use -g installation command from the first section **inside the guest**, set the browser environment for shells managed by mise:

~~~sh
mise set -g BROWSER=browser-bridge
mise exec -- browser-bridge open https://github.com/login/device
~~~

With mise shell activation, the BROWSER value becomes available to programs started from your shell. If you are not using shell activation, run tools via mise exec or export BROWSER=browser-bridge in your shell profile.

Some programs ignore BROWSER and invoke xdg-open. To cover those, create a simple wrapper that continues to work across browser-bridge version upgrades:

~~~sh
mkdir -p ~/.local/bin
if [ -e ~/.local/bin/xdg-open ] || [ -L ~/.local/bin/xdg-open ]; then
  echo "xdg-open already exists; inspect it before replacing" >&2
else
  cat > ~/.local/bin/xdg-open <<'SH'
#!/bin/sh
exec mise exec -- browser-bridge "$@"
SH
  chmod +x ~/.local/bin/xdg-open
fi
export PATH="$HOME/.local/bin:$PATH"
xdg-open https://github.com/login/device
~~~

Put ~/.local/bin on PATH persistently in your Linux shell profile. The wrapper requires the mise executable on PATH, which is normally already true in a mise-managed shell.

### fish: claiming `open` and `ofd`

fish ships a built-in `open` function that calls `xdg-open`, and it shadows any `open` executable on PATH. A PATH wrapper alone therefore never claims `open` in interactive fish. The bootstrap instead deploys a function definition to `~/.config/fish/conf.d/lima-bridge.fish`, which fish sources automatically at startup and which takes precedence over the built-in:

~~~fish
function open --description 'Open URL or path on the macOS host (lima-bridge)' --wraps=browser-bridge
    if test (count $argv) -eq 0
        browser-bridge open
    else
        for arg in $argv
            browser-bridge open $arg
        end
    end
end
~~~

To install it manually, write that snippet to the path above. Note the deliberate differences from fish's built-in `open`:

- `open` without arguments opens the current directory on the host instead of reporting an error.
- Multiple targets are opened one by one, like the built-in.
- macOS `open` flags such as `-a App` are not supported; `browser-bridge open` takes a single URL or path per call.

An existing `ofd` convenience alias (`alias ofd='open $PWD'`, carried over from a macOS fish config) needs no change: fish resolves `open` at call time, so `ofd` picks up the claimed function automatically. Do not redefine `ofd` in the snippet — `conf.d` is sourced before `~/.config/fish/config.fish.d/*.fish`, so a personal alias there would win anyway. Remove the snippet file to hand `open` back to fish.

**No guest daemon, systemd unit, launchd configuration, or socket server is necessary on Linux.** The CLI connects to ~/.lima-browser-bridge.sock, which is provided by Lima's reverse forwarding. Use browser-bridge open https://example.org --socket /custom/path if you configure a different guest socket. On macOS the CLI connects to the local listener at ~/.lima/browser-bridge.sock by default, so clients running on the host work without a Lima socket.

## Browser and Finder

~~~sh
browser-bridge open https://github.com
browser-bridge open                      # current directory in a Finder window
browser-bridge open /Users/you/projects
browser-bridge open ../other-project     # relative paths are resolved in Lima
browser-bridge reveal /Users/you/projects/notes.txt
browser-bridge open file:///Users/you/projects
xdg-open /Users/you/projects
~~~

File paths are interpreted on the **macOS host**, not on Linux. Relative paths (and `open` without an argument) are resolved to absolute paths in Lima first, exactly like for `code`, so they must be accessible under the same absolute path on macOS. Symlinks are resolved on the client before sending, for every action (`open`, `reveal`, `code`, and thus a fish `ofd` alias on top of `open`): a guest symlink such as `~/projects -> /Users/you/projects` into the Lima mount is sent as its real host-visible path, so `browser-bridge open ~/projects` works from anywhere. A Linux-only path (for example /home/user/repo, or a guest home directory that is not itself a symlink into the mount) still cannot be opened in Finder. open launches files in their default macOS app (directories in Finder); reveal selects them in Finder.

## VS Code on the macOS host

Run the updated bridge on both the macOS host and the Lima guest. VS Code
Stable must be installed on macOS. The host opens it by bundle identifier, so
the VS Code shell command does not need to be installed on macOS.

From a source checkout, put its `bin` directory on the Lima shell's PATH to
enable the bundled `code` command:

```sh
export PATH="/path/to/lima-bridge/bin:$PATH"
cd /Users/you/projects
code .
code "/Users/you/projects/My Project/README.md"
```

With a mise installation that includes the `code` subcommand, you can invoke
`mise exec -- browser-bridge code .` or create an executable
`~/.local/bin/code` with these contents:

```sh
#!/bin/sh
exec mise exec -- browser-bridge code "$@"
```

`code` accepts one file or directory and defaults to the current directory.
Relative paths are resolved in Lima and must be accessible under the same
absolute path on macOS.

## Secrets in a dedicated macOS keychain

The guest can store and read secrets in a **separate keychain file on the macOS host**. The host only ever talks to that file (it passes the path to `/usr/bin/security`), so the guest cannot reach your login keychain.

### 1. Provision the keychain and unlock credential

The listener requires an existing **password-protected** keychain. It never creates a keychain, never uses an empty password, and never falls back to an unprotected setup. Create the dedicated keychain once on the macOS host (or convert an existing keychain created by an older version):

```sh
KC="$HOME/Library/Keychains/lima.keychain-db"
security create-keychain "$KC"       # for a new keychain; prompts for a password
# For an existing empty-password keychain instead, run:
# security set-keychain-password "$KC" # prompts for the old and new passwords
```

Store that same password as a generic-password item in the unlocked login keychain. Put `-w` **at the end** so the command prompts for the value; do not supply the password as an argument:

```sh
security add-generic-password -U \
  -a "$USER" \
  -s "lima-bridge/keychain-password" \
  "$HOME/Library/Keychains/login.keychain-db" \
  -w
```

The item defaults are **service** `lima-bridge/keychain-password` and **account** `$USER`. The item must be readable by `/usr/bin/security` (which creates its own items as a trusted client). The LaunchAgent reads the item at startup and calls the macOS Security.framework directly to unlock the dedicated keychain. The password is not passed in process arguments, written to disk, or logged.

If the login keychain is locked, the item is missing or inaccessible, the password is wrong, or the dedicated keychain does not exist, the bridge logs a warning and leaves secret access unavailable. Browser and Finder requests continue to work. After correcting the keychain or credential item, restart the listener with `browser-bridge restart`.

Items written through the bridge are created by `/usr/bin/security`, which macOS trusts for its own items, so neither reading nor overwriting them raises an access dialog in the headless listener.

### 2. Host options

`serve` accepts, as arguments in the launchd `args` array or as environment variables:

| Option | Environment | Meaning |
| --- | --- | --- |
| `--keychain PATH` | `BROWSER_BRIDGE_KEYCHAIN` | Keychain file, default `~/Library/Keychains/lima.keychain-db` |
| `--secret-prefix PREFIX` | `BROWSER_BRIDGE_SECRET_PREFIX` | Prepended to every service name on the host, default empty |
| `--read-only-secrets` | | Refuse `secret set` and `secret delete` |
| `--no-secrets` | | Disable all secret actions |

For password-protected keychains, the unlock item is read from the login keychain. Override the defaults with `BROWSER_BRIDGE_KEYCHAIN_PASSWORD_SERVICE` and `BROWSER_BRIDGE_KEYCHAIN_PASSWORD_ACCOUNT` in the LaunchAgent environment.

The prefix confines the guest to a namespace: with `--secret-prefix lima/`, `browser-bridge secret get app` reads the keychain item with service `lima/app`. Pointing `--keychain` at `login.keychain-db` or `System.keychain` is refused unless a prefix is set.

~~~toml
args = ["exec", "--", "browser-bridge", "serve", "--secret-prefix", "lima/"]
~~~

### 3. Use it from Lima

~~~sh
printf %s 'hunter2' | browser-bridge secret set my-app     # account defaults to "lima"
browser-bridge secret get my-app
browser-bridge secret get -n my-app jan                    # explicit account, no trailing newline
browser-bridge secret delete my-app
~~~

`secret set` reads the value from stdin (or prompts on a terminal), so it never appears in a process list. Service names are letters, digits, `.`, `_`, `-`, with `/` between parts (`team/my-app`). Values are UTF-8 without newlines. The host writes through `security -i`, whose command line is limited to 4 KiB, so a value can hold about 3.9 KB (less with long names or keychain paths); larger values fail with `secret too large`. Overwriting an existing secret does not ask for the keychain password. Exit code 3 means "not found".

### 4. Run a command with secrets

`run` sets environment variables from secrets and then replaces itself with the command, like `doppler run` or `op run`. `VAR=NAME` takes the whole value. `VAR=NAME#POINTER` parses the value as JSON and takes the part an [RFC 6901](https://www.rfc-editor.org/rfc/rfc6901) JSON Pointer selects: `#/password`, `#/db/hosts/0`, with `~1` for `/` and `~0` for `~` inside keys. Non-string values are exported as compact JSON. Each secret is fetched once; nothing is written to disk or shows up in the process list.

~~~sh
browser-bridge run \
  -e OPENSEARCH_URL=opensearch#/url \
  -e OPENSEARCH_PASSWORD=opensearch#/password \
  -- uvx opensearch-mcp-server-py
~~~

This keeps MCP client configs declarative, for example in `.mcp.json`:

~~~json
"opensearch": {
  "command": "browser-bridge",
  "args": ["run", "-e", "OPENSEARCH_URL=opensearch#/url", "-e", "OPENSEARCH_PASSWORD=opensearch#/password",
           "--", "uvx", "opensearch-mcp-server-py"]
}
~~~

A missing secret exits with 3, a missing JSON value with 2; the command is not started in either case.

### 5. keyring backend for the guest

With the Python [`keyring`](https://pypi.org/project/keyring/) package installed in the guest (for example `mise use -g pipx:keyring` or `pipx install keyring`):

~~~sh
browser-bridge keyring install       # writes the backend and ~/.config/python_keyring/keyringrc.cfg
keyring set my-app jan
keyring get my-app jan
keyring del my-app jan
~~~

`keyring install` puts `browser_bridge_keyring.py` into `~/.local/share/browser-bridge` and points keyring at it. It does not replace an existing keyringrc.cfg unless you pass `--force`. From then on every program in the guest that uses `keyring` stores its secrets in the host keychain. The service name is the keychain service (with the host prefix), the username is the account.

Secrets set with keyring or `browser-bridge secret set` are the same items on the host: `security find-generic-password -s my-app -a jan -w ~/Library/Keychains/lima.keychain-db`.

## CLI reference

~~~text
browser-bridge open [URL_OR_HOST_PATH] [--socket GUEST_SOCKET]   # default: current directory
browser-bridge reveal HOST_PATH [--socket GUEST_SOCKET]
browser-bridge code [HOST_PATH] [--socket GUEST_SOCKET]
browser-bridge secret get [-n] NAME [ACCOUNT] [--socket GUEST_SOCKET]
browser-bridge secret set NAME [ACCOUNT] [--socket GUEST_SOCKET]    # value from stdin
browser-bridge secret delete NAME [ACCOUNT] [--socket GUEST_SOCKET]
browser-bridge run [-e VAR=NAME[#POINTER]]... [--socket GUEST_SOCKET] -- COMMAND [ARG ...]
browser-bridge keyring install [--dir DIR] [--force]
browser-bridge status [--socket GUEST_SOCKET]                    # client vs. host version, exit 1 if different
browser-bridge restart [--label LAUNCHD_LABEL]                   # macOS: restart the launchd listener
browser-bridge serve [--socket HOST_SOCKET] [--keychain PATH] [--secret-prefix PREFIX]
                     [--read-only-secrets] [--no-secrets]       # macOS only
browser-bridge URL_OR_HOST_PATH              # BROWSER / xdg-open compatible
browser-bridge --version
~~~

## Security

No network listener. The host service runs as the macOS user with a private 0600 Unix socket, accepts open with HTTP(S) URLs or absolute host paths, and reveal and code with absolute host paths, and invokes /usr/bin/open without a shell. A trusted guest with access to the socket can still ask the host to open local files or applications; do not expose the socket to untrusted workloads. The tool does not transfer files.

**Secrets:** every process in the guest that can reach the socket can read, overwrite and delete every item in the configured keychain (within the prefix). Keep that keychain dedicated to what the guest may see, and use `--read-only-secrets` or `--no-secrets` where that fits. Names and values are validated on the host, `/usr/bin/security` is run without a shell, and a value is passed to it over stdin and checked by reading it back. Secrets are never logged.

## Development

~~~sh
python3 -m unittest discover -s tests -v
~~~

The tests never touch a real keychain: the macOS `security` tool is mocked, because creating or deleting keychains changes the user's keychain search list.

MIT license. Mise-only from v0.2.0 onward; the historical v0.1.0 Homebrew packaging is not maintained.
