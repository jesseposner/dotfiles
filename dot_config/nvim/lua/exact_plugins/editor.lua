return {
  {
    "gbprod/cutlass.nvim",
    event = "VeryLazy",
    opts = {
      cut_key = "m",
    },
  },
  {
    "kylechui/nvim-surround",
    version = "^4.0.0",
    event = "VeryLazy",
    opts = {},
  },
  {
    "smart-splits-nvim/smart-splits.nvim",
    version = "^3.0.0",
    lazy = false,
    dependencies = {
      {
        "smart-splits-nvim/backend-tmux",
        main = "smart-splits-backend-tmux",
      },
    },
    opts = {
      mux = {
        backend = "smart-splits-backend-tmux",
        warn_if_unusable = false,
      },
    },
    config = function(_, opts)
      local ss = require("smart-splits")
      ss.setup(opts)
      -- Navigation across Neovim splits and tmux panes
      vim.keymap.set("n", "<C-h>", ss.move_cursor_left, { desc = "Move to left split/pane" })
      vim.keymap.set("n", "<C-j>", ss.move_cursor_down, { desc = "Move to lower split/pane" })
      vim.keymap.set("n", "<C-k>", ss.move_cursor_up, { desc = "Move to upper split/pane" })
      vim.keymap.set("n", "<C-l>", ss.move_cursor_right, { desc = "Move to right split/pane" })
      -- Unified resizing across Neovim splits and tmux panes
      vim.keymap.set("n", "<M-h>", ss.resize_left, { desc = "Resize split/pane left" })
      vim.keymap.set("n", "<M-j>", ss.resize_down, { desc = "Resize split/pane down" })
      vim.keymap.set("n", "<M-k>", ss.resize_up, { desc = "Resize split/pane up" })
      vim.keymap.set("n", "<M-l>", ss.resize_right, { desc = "Resize split/pane right" })
    end,
  },
}
