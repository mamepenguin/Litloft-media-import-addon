/**
 * SPEC-ADDON-199 I8 in Japanese. The shared test setup renders English, so
 * this file resolves keys against the merged ja tree.
 */
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";

// Not a literal: a missing module then fails each test, not the whole file.
const X_PLAYER = "../XPlayer";

type VideoPlayerProps = Record<string, unknown> & { onError?: () => void };

const core = vi.hoisted(() => ({ props: [] as VideoPlayerProps[] }));

vi.mock("next-intl", async () => {
  const ja = (await import("@/messages/ja.json")).default as Record<string, unknown>;
  const lookup = (path: string): unknown =>
    path.split(".").reduce<unknown>(
      (node, part) =>
        typeof node === "object" && node !== null
          ? (node as Record<string, unknown>)[part]
          : undefined,
      ja,
    );
  const useTranslations = (namespace?: string) => (key: string) => {
    const path = namespace === undefined ? key : `${namespace}.${key}`;
    const raw = lookup(path);
    return typeof raw === "string" ? raw : path;
  };
  return {
    useTranslations,
    useLocale: () => "ja",
    NextIntlClientProvider: ({ children }: { children: React.ReactNode }) => children,
  };
});

vi.mock("@/components/VideoPlayer", async () => {
  const React = await import("react");
  return {
    VideoPlayer: React.forwardRef(function VideoPlayerStub(props: VideoPlayerProps, _ref) {
      core.props.push(props);
      return <div data-testid="core-video-player" />;
    }),
  };
});

afterEach(() => {
  cleanup();
  core.props.length = 0;
});

describe("XPlayer in Japanese (SPEC-ADDON-199 I8)", () => {
  it("shows the Japanese failure message", async () => {
    const XPlayer = (await import(/* @vite-ignore */ X_PLAYER)).default;
    render(
      <XPlayer fileId="f1" url="https://x.com/someone/status/1860000000000000001" />,
    );

    act(() => core.props[core.props.length - 1].onError!());

    expect(screen.getByText("この動画を再生できませんでした。")).toBeInTheDocument();
  });
});
