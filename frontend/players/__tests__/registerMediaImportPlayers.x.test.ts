/** SPEC-ADDON-199 I9: loading the addon's slot module registers the `x` player. */
import { describe, expect, it } from "vitest";

import { getLoftPlayer } from "@/components/loft/playerRegistry";

// Not a literal: a missing module then fails each test, not the whole file.
const X_PLAYER = "../XPlayer";

describe("Media Import player registration (SPEC-ADDON-199 I9)", () => {
  it("registers XPlayer for x and keeps YouTube and Vimeo", async () => {
    await import("../../slots");
    const XPlayer = (await import(/* @vite-ignore */ X_PLAYER)).default;
    const YouTubeEmbed = (await import("../YouTubeEmbed")).default;
    const VimeoEmbed = (await import("../VimeoEmbed")).default;

    expect(getLoftPlayer("x")).toBe(XPlayer);
    expect(getLoftPlayer("youtube")).toBe(YouTubeEmbed);
    expect(getLoftPlayer("vimeo")).toBe(VimeoEmbed);
  });
});
