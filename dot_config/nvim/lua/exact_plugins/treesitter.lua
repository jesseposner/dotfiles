return {
  "nvim-treesitter/nvim-treesitter",
  branch = "main",
  lazy = false,
  build = ":TSUpdate",
  config = function()
    require("nvim-treesitter").install({
      "go", "rust", "python", "typescript", "javascript",
      "lua", "markdown", "markdown_inline", "json", "yaml",
      "html", "css", "bash", "toml", "vim", "vimdoc",
    })

    -- nvim-treesitter's main branch no longer auto-starts highlighting.
    vim.api.nvim_create_autocmd("FileType", {
      callback = function(ev)
        pcall(vim.treesitter.start, ev.buf)
      end,
    })
  end,
}
