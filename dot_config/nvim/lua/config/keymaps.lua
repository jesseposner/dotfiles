local map = vim.keymap.set

-- Prettify JSON with jq (moved off <C-j> so it never shadows split/pane navigation)
map("n", "<leader>jq", ":%!jq<CR>", { silent = true, desc = "Prettify JSON with jq" })

-- Paste over selection without yanking
map("x", "p", '"_dP')

-- Clear search highlight
map("n", "<C-S>", ":nohlsearch<CR>", { silent = true })
