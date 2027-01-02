# dotfiles

macOS dotfiles managed with [chezmoi](https://www.chezmoi.io/).

## What's included

- **Neovim** — modular Lua config with lazy.nvim, native LSP (ty/ruff/gopls/rust-analyzer/ts_ls/lua_ls), blink.cmp, treesitter, snacks.nvim (picker + explorer), oil.nvim, smart-splits.nvim, conform.nvim, render-markdown + live-preview
- **Fish** — vi mode, OneDark syntax theme, Starship prompt, zoxide
- **Ghostty** — Atom One Dark theme, MesloLGS Nerd Font Mono, quick terminal, shell integration
- **tmux** — C-a prefix, vi mode, native OSC 52 clipboard, smart-splits navigation/resizing, OneDark status bar with powerline separators, tmux-resurrect (managed via chezmoi externals, no TPM), agent session persistence (after a reboot, every pane can go back to its exact conversation)
- **Starship** — cross-shell prompt (fish, bash, zsh) with shell name indicator
- **Git** — GPG-signed commits, delta syntax-highlighted diffs, histogram algorithm
- **Bash / Zsh** — minimal configs with Starship and `EDITOR=nvim`
- **Global Agent Instructions** — portable `~/.agents/GLOBAL_INSTRUCTIONS.md` (symlinkable across Claude Code, Codex, Gemini/Antigravity, OpenCode, etc.) with an automatic `~/.agents/LOCAL_INSTRUCTIONS.md` overlay hook for machine-specific tools and preferences
- **mdpdf** — custom markdown-to-PDF converter with Splendor editorial theme

## Install

```sh
# Install Homebrew, then:
brew install chezmoi
chezmoi init https://github.com/jesseposner/dotfiles.git
chezmoi apply

# Install dependencies
chezmoi cd && make all
```

## Keybindings

See [KEYBINDINGS.md](KEYBINDINGS.md) for the full cheatsheet — tmux, Neovim, Fish, and cross-tool navigation.

## Update

```sh
chezmoi update
```
