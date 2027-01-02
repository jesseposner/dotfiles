return {
  "folke/snacks.nvim",
  priority = 1000,
  lazy = false,
  opts = {
    bigfile = { enabled = true },
    explorer = { replace_netrw = true },
    picker = { enabled = true },
    quickfile = { enabled = true },
  },
  keys = {
    { "<leader>n", function() Snacks.explorer() end, desc = "Toggle file explorer" },
    { "<leader>f", function() Snacks.picker.files() end, desc = "Find files" },
    { "<leader>p", function() Snacks.picker.files() end, desc = "Find files" },
    { "<leader>b", function() Snacks.picker.buffers() end, desc = "Buffers" },
    { "<C-b>", function() Snacks.picker.buffers() end, desc = "Buffers" },
    { "<leader>g", function() Snacks.picker.grep() end, desc = "Live grep" },
  },
}
