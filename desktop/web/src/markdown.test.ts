import { afterEach, describe, expect, it } from "vitest";
import { renderMarkdown, sanitizeHtml, setRedactionSecrets } from "./markdown";

afterEach(() => setRedactionSecrets([]));

describe("renderMarkdown", () => {
  it("strips <img onerror> handlers", () => {
    const html = renderMarkdown('<img src="x" onerror="alert(document.cookie)">**hi**');
    expect(html).not.toMatch(/onerror/i);
    expect(html).not.toContain("alert(document.cookie)");
    expect(html).toContain("<strong>hi</strong>");
  });

  it("strips script, iframe and javascript: links", () => {
    const html = renderMarkdown(
      '<script>alert(1)</script><iframe src="//evil"></iframe>\n\n<a href="javascript:alert(1)">x</a>',
    );
    expect(html).not.toMatch(/<script|<iframe/i);
    expect(html).not.toMatch(/href="javascript:/i);
  });

  it("keeps normal markdown and code blocks", () => {
    const html = renderMarkdown("```ts\nconst a = 1;\n```\n\n`inline`");
    expect(html).toContain("<pre><code");
    expect(html).toContain("<code>inline</code>");
  });

  it("removes the daemon token from rendered content", () => {
    setRedactionSecrets(["super-secret-token"]);
    const html = renderMarkdown("token: super-secret-token");
    expect(html).not.toContain("super-secret-token");
    expect(html).toContain("***");
  });

  it("sanitizeHtml strips event handlers from raw html", () => {
    expect(sanitizeHtml('<div onmouseover="x()">ok</div>')).not.toMatch(/onmouseover/i);
  });
});