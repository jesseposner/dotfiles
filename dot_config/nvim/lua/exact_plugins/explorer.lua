return {
  "stevearc/oil.nvim",
  dependencies = { "nvim-mini/mini.icons" },
  cmd = "Oil",
  keys = {
    { "-", "<cmd>Oil<CR>", desc = "Open parent directory (Oil)" },
  },
  opts = {
    default_file_explorer = false,
    view_options = {
      show_hidden = true,
    },
  },
}
