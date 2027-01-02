# Bootstrap a fresh macOS machine with dotfiles dependencies.
# Run: chezmoi cd && make

# Core tools required by the dotfiles
brew:
	brew install fish neovim tmux starship chezmoi
	brew install fzf ripgrep tree-sitter-cli jq git-delta zoxide
	brew install rbenv ruby-build uv
	brew install python3  # tmux Claude-session persistence hooks call /opt/homebrew/bin/python3

# Font used by Ghostty and Neovim
font:
	brew install --cask font-meslo-lg-nerd-font

# Terminal
terminal:
	brew install --cask ghostty

# Rust
rust:
	curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh

# Set fish as default shell
shell:
	echo /opt/homebrew/bin/fish | sudo tee -a /etc/shells
	chsh -s /opt/homebrew/bin/fish

# Install Neovim plugins and LSP servers
nvim:
	nvim --headless "+Lazy! sync" +qa

# Markdown to PDF tool (puppeteer + marked)
mdpdf:
	cd ~/.local/share/mdpdf && npm install

# Everything for a fresh macOS machine
all: brew font terminal rust shell nvim mdpdf
	@echo "Done. tmux-resurrect is installed automatically by chezmoi apply."

# Core tools for Ubuntu/Debian Linux
linux-apt:
	sudo apt-get update
	sudo apt-get install -y --no-install-recommends \
		fish neovim tmux fzf ripgrep jq zoxide lsof curl git git-lfs gh \
		build-essential pkg-config libssl-dev cmake unzip ca-certificates

linux-shell:
	grep -qxF /usr/bin/fish /etc/shells || echo /usr/bin/fish | sudo tee -a /etc/shells
	sudo chsh -s /usr/bin/fish "$$USER"

linux: linux-apt linux-shell nvim
	@echo "Done. tmux-resurrect is installed automatically by chezmoi apply."

.PHONY: brew font terminal rust shell nvim mdpdf all linux-apt linux-shell linux
