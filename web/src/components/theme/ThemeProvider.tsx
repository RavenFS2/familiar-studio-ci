import { type ReactNode, useEffect } from "react";
import { ThemeProvider as NextThemesProvider, useTheme } from "next-themes";
import { setThemeSource } from "@/lib/nativeBridge";

/**
 * Mirrors the in-app theme selection onto native shell chrome. Renders nothing.
 */
function NativeThemeSync() {
  const { theme } = useTheme();
  useEffect(() => {
    if (theme === "light" || theme === "dark" || theme === "system") {
      setThemeSource(theme);
    }
  }, [theme]);
  return null;
}

/**
 * App-wide theme provider configured for Tailwind's `.dark` class variant.
 *
 * Defaults to DARK rather than the OS preference, and stores explicit user
 * selection under an web-specific key so it does not collide with unrelated
 * local apps on the same host.
 *
 * Dark is the default because the brand look is defined on a dark canvas —
 * the royal-purple palette lives in the `.dark` token block, and in light mode
 * the app renders as a mostly-white shell with no brand identity at all. With
 * `defaultTheme="system"` a light-OS user met that shell on every fresh origin
 * and reasonably read it as "the theme is broken". `enableSystem` stays on, so
 * System remains selectable in Appearance settings for anyone who wants it.
 *
 * @param children React tree that should inherit theme context.
 * @returns React provider wrapping the app.
 */
export function ThemeProvider({ children }: { children: ReactNode }) {
  return (
    <NextThemesProvider
      attribute="class"
      defaultTheme="dark"
      enableSystem
      disableTransitionOnChange
      storageKey="web-theme"
    >
      <NativeThemeSync />
      {children}
    </NextThemesProvider>
  );
}
