# Keybindings Cheatsheet

Vi-mode everywhere. Leader key is `,` in Neovim, prefix is `Ctrl-a` in tmux.

## tmux

### Basics

| Key | Action |
|-----|--------|
| `C-a` | Prefix (replaces default `C-b`) |
| `C-a C-a` | Send literal `C-a` to inner program |

### Windows

| Key | Action |
|-----|--------|
| `C-a c` | Create window |
| `C-a n` | Next window |
| `C-a p` | Previous window |
| `C-a 0-9` | Switch to window by number |
| `C-a w` | Visual window/pane picker |
| `C-a ,` | Rename window |
| `C-a &` | Close window |

### Panes

| Key | Action |
|-----|--------|
| `C-a %` | Split vertically |
| `C-a "` | Split horizontally |
| `C-h/j/k/l` | Navigate panes & Neovim splits (smart-splits) |
| `C-\` | Previous tmux pane |
| `Opt-h/j/k/l` | Resize panes & Neovim splits (smart-splits) |
| `C-a z` | Toggle pane zoom |
| `C-a x` | Close pane |
| `C-a {` / `C-a }` | Swap pane left / right |
| `C-a Space` | Cycle pane layouts |

### Copy Mode (vi)

| Key | Action |
|-----|--------|
| `C-a [` | Enter copy mode |
| `v` | Begin selection |
| `y` | Yank selection to system clipboard (native OSC 52 — works locally & over SSH) |
| `Y` | Yank and paste into active pane |
| `q` | Exit copy mode |
| `/` | Search forward |
| `?` | Search backward |

### Sessions

| Key | Action |
|-----|--------|
| `C-a d` | Detach |
| `C-a s` | List sessions |
| `C-a $` | Rename session |
| `C-a (` / `C-a )` | Previous / next session |
| `C-a C-s` | Save session (resurrect) |
| `C-a C-r` | Restore session (resurrect) |
| `C-a S` | Save everything now, including which agent conversation is in each pane |

Sessions auto-save every 15 minutes via an external LaunchAgent/timer. Nothing comes back by
itself after a reboot: if you use Arche on macOS, open it before starting tmux to choose what
to bring back; otherwise, `C-a C-r` restores the panes with their agents asleep, and Enter
wakes one. See `~/.config/tmux/claude-sessions.README.md`.

### Agents (Arche)

Only on machines with `~/src/arche`.

| Key | Action |
|-----|--------|
| `C-a a` | Go to the next agent that's waiting for you or finished |
| `C-a A` | Menu of all of them |
| `C-a b` | What is this pane? Its brief, in a pop-up |
| `C-a h` | Search every past conversation |
| `C-a Tab` | Find a window by its name or pane labels |
| `C-a H` | Open the Arche manual |

A yellow `!` on a tab means an agent in it is waiting for you. A green dot means one
finished and you haven't looked yet.

---

## Cross-Tool Navigation & Resizing

`Ctrl-h/j/k/l` moves seamlessly and `Option-h/j/k/l` resizes seamlessly across tmux panes **and** Neovim splits via `smart-splits.nvim`. No prefix needed.

| Key | Action |
|-----|--------|
| `C-h` / `C-j` / `C-k` / `C-l` | Move left / down / up / right |
| `C-\` | Move to previous tmux pane |
| `Opt-h` / `Opt-j` / `Opt-k` / `Opt-l` | Resize left / down / up / right |

---

## Neovim

Leader key: `,` (comma)

### Navigation & Search

| Key | Action |
|-----|--------|
| `,f` or `,p` | Find files (`snacks.picker`) |
| `,g` | Live grep (`snacks.picker`) |
| `,b` or `C-b` | Browse buffers (`snacks.picker`) |
| `,n` | Toggle file explorer sidebar (`snacks.explorer`) |
| `-` | Open parent directory as editable buffer (`oil.nvim`) |
| `C-w v` | Split vertically |
| `C-w s` | Split horizontally |
| `C-w o` | Close all other splits |

### Editing

| Key | Action |
|-----|--------|
| `m` | Cut (replaces `d` via `cutlass.nvim`) |
| `mm` | Cut line |
| `M` | Cut to end of line |
| `d` | Delete without yanking |
| `p` (visual) | Paste over selection without yanking |
| `cs"'` | Change surrounding `"` to `'` (`nvim-surround`) |
| `ds"` | Delete surrounding `"` |
| `ysiw"` | Add `"` around word |
| `,jq` | Prettify JSON with `jq` |
| `C-s` | Clear search highlight |
| `gc` | Comment/uncomment (built-in) |

### Markdown & Preview

| Command | Action |
|---------|--------|
| *(automatic on `.md`)* | In-buffer rendering (`render-markdown.nvim`) |
| `:LivePreview start` | Live browser preview for Markdown, HTML, SVG (`live-preview.nvim`) |

### LSP

| Key | Action |
|-----|--------|
| `gd` | Go to definition |
| `gr` | Find references |
| `K` | Hover documentation |
| `,rn` | Rename symbol |
| `,ca` | Code action |
| `]d` / `[d` | Next / previous diagnostic (built-in) |

### Completion (blink.cmp)

| Key | Action |
|-----|--------|
| `Tab` | Next completion / snippet forward |
| `S-Tab` | Previous completion / snippet backward |
| `Enter` | Accept completion |
| `C-Space` | Show completions / toggle docs |
| `C-e` | Cancel completion |
| `C-d` / `C-u` | Scroll docs down / up |

---

## Fish Shell

Vi-mode is enabled. Press `Esc` to enter normal mode, `i` to return to insert mode.

| Key | Action |
|-----|--------|
| `z <dir>` | Smart cd (zoxide) |
| `Esc` | Enter vi normal mode |
| `i` / `a` | Insert / append |
| `/` | Search command history |
| `v` (normal) | Open command in `$EDITOR` |

---

## Ghostty

| Key | Action |
|-----|--------|
| `Shift+Enter` | Insert newline in CLI tools (Claude Code, Codex, Antigravity) |
| `Option+key` | Send alt-key sequences (`macos-option-as-alt = true`) |
