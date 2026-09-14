/// <reference types="node" />
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const light = readFileSync("src/assets/familiar-studio-wordmark.svg", "utf8");
const dark = readFileSync("src/assets/familiar-studio-wordmark-dark.svg", "utf8");

function srgbChannel(value: number): number {
  const c = value / 255;
  return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
}

function relativeLuminance(hex: string): number {
  const h = hex.replace("#", "");
  const r = Number.parseInt(h.slice(0, 2), 16);
  const g = Number.parseInt(h.slice(2, 4), 16);
  const b = Number.parseInt(h.slice(4, 6), 16);
  return 0.2126 * srgbChannel(r) + 0.7152 * srgbChannel(g) + 0.0722 * srgbChannel(b);
}

function contrastRatio(a: string, b: string): number {
  const l1 = relativeLuminance(a);
  const l2 = relativeLuminance(b);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function textFill(svg: string): string {
  const match = svg.match(/<text\b[^>]*\bfill="(#[0-9A-Fa-f]{6})"/);
  if (!match) throw new Error("wordmark <text> is missing a hex fill");
  return match[1];
}

const WCAG_AA_NORMAL_TEXT = 4.5;

describe("Familiar Studio sidebar wordmarks", () => {
  it("embeds the raven-crest mark (PR #10 icon) instead of a placeholder path", () => {
    for (const svg of [light, dark]) {
      expect(svg).toContain("data:image/png;base64,");
      expect(svg).toContain('aria-label="Familiar Studio"');
      expect(svg).toContain(">Familiar Studio</text>");
      // The old 15px-tall wordmark used a 520×64 viewBox; the readable mark is 32 tall.
      expect(svg).toContain('viewBox="0 0 184 32"');
    }
  });

  it("keeps independent light and dark SVGs (no CSS invert)", () => {
    expect(light).not.toEqual(dark);
    expect(light).not.toMatch(/invert/i);
    expect(dark).not.toMatch(/invert/i);
    expect(textFill(light).toUpperCase()).toBe("#27272A");
    expect(textFill(dark).toUpperCase()).toBe("#F4F5F7");
  });

  it.each([
    ["background", "#0a0812"],
    ["sidebar rgb", "#0e0a16"],
    ["card-solid", "#1a1428"],
    ["secondary", "#221a32"],
  ])("dark wordmark text meets WCAG AA on %s", (_name, surface) => {
    expect(contrastRatio(textFill(dark), surface)).toBeGreaterThanOrEqual(WCAG_AA_NORMAL_TEXT);
  });

  it.each([
    ["sidebar start", "#fbfaff"],
    ["sidebar end", "#f0eaf8"],
    ["white", "#ffffff"],
  ])("light wordmark text meets WCAG AA on %s", (_name, surface) => {
    expect(contrastRatio(textFill(light), surface)).toBeGreaterThanOrEqual(WCAG_AA_NORMAL_TEXT);
  });
});
