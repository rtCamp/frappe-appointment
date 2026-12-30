export type Theme = "dark" | "light" | "system"

export type ThemeProviderState = {
  theme: Theme
  /** Whether the page is dark now, also when it follows the system. */
  isDark: boolean
  setTheme: (theme: Theme) => void
}
