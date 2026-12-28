// PR associations and the session's scratch `pages` outlive the visible terminal frame.
// Always offer them alongside transient parser links, without duplicating the same URL.
export function paneLinks(pane, pages = []) {
  const { prs, kept, transient } = groups(pane, pages);
  return [...new Set([...prs, ...kept, ...transient])];
}

// The overview's Links, by kind: what the screen links now that is neither a PR nor a
// page, then the PRs (newest first: the watcher keeps them oldest first) and the pages
// (In progress first, then newest), each led by any the screen links now, PRs then by
// those the latest read works on (working_prs).
export function linkGroups(pane, pages = []) {
  const { prs, kept, transient } = groups(pane, pages), shown = (l) => transient.includes(l);
  const now = new Set((Array.isArray(pane?.working_prs) ? pane.working_prs : []).map((pr) => `https://github.com/${pr?.repo}/pull/${pr?.number}`.toLowerCase()));
  const first = (list, ...tests) => list.toSorted((a, b) => tests.reduce((d, t) => d || t(b) - t(a), 0));
  return { screen: transient.filter((l) => !prs.includes(l) && !kept.includes(l)),
    prs: first(prs.reverse(), shown, (l) => now.has(l.href.toLowerCase())), pages: first(kept, shown, (p) => !!p.pending) };
}

function groups(pane, pages) {
  const tracked = (Array.isArray(pane?.prs) ? pane.prs : []).flatMap((pr) => {
    if (!pr || typeof pr.repo !== "string" ||
        pr.repo.length > 256 ||
        !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(pr.repo) ||
        pr.repo.split("/").some((part) => part === "." || part === "..") ||
        !Number.isSafeInteger(pr.number) || pr.number <= 0) return [];
    const ref = `${pr.repo}#${pr.number}`;
    const title = typeof pr.title === "string" && pr.title.trim();
    // A state GitHub never gave (another repo's, a lookup that failed) gets no chip, not "Open".
    const state = { MERGED: "Merged", CLOSED: "Closed", OPEN: pr.draft ? "Draft" : "Open" }[pr.state];
    return [{ href: `https://github.com/${pr.repo}/pull/${pr.number}`,
      text: title || ref, ...(title ? { detail: ref } : {}), ...(state ? { state } : {}) }];
  });
  const key = (href) => {
    try {
      const url = new URL(href);
      return /^https?:$/.test(url.protocol) ? url.href.replace(/\/$/, "") : null;
    } catch { return null; }
  };
  const seen = new Set();
  const accept = (link) => {
    const k = key(link?.href);
    if (!k || seen.has(k)) return false;
    seen.add(k);
    return true;
  };
  const [prs, kept] = [tracked, pages].map((list) => list.slice(0, 64).filter(accept)); // a cap each
  // A screen link to a page or PR is that link, titled, wherever it would otherwise sit.
  const durable = new Map([...prs, ...kept].map((link) => [key(link.href), link]));
  // Newest on the screen first (the watcher stamps when each first showed), else as listed.
  const screen = (Array.isArray(pane?.links) ? pane.links : []).toSorted((a, b) => (Number(b?.seen) || 0) - (Number(a?.seen) || 0));
  const transient = [...new Set(screen.map((link) => durable.get(key(link?.href))).filter(Boolean)),
    ...screen.filter(accept).slice(0, 3).map(({ href, text }) => ({ href, text }))];
  return { prs, kept, transient };
}

// The pull requests a question is about: the one it links (a GitHub PR the pane never worked on
// too), then each of the pane's it names (by its number; another repository's than the linked
// PR's of the same number only as owner/name#N). The linked one keeps where its link goes (`open`: a
// comment, a tab) and, untitled, the link's words.
export function askPrs(pane) {
  const q = pane?.question || {}, named = askLink(pane), pr = named && prUrl(named.href), said = `${q.prompt || ""} ${q.ask || ""}`;
  const linked = (p) => !!named && samePr(named, p.href), says = (p) => { const [, , , o, n, , num] = p.href.split("/");
    return new RegExp(`#${num}(?!\\d)`).test(said) && (num !== pr?.split("/").pop() || new RegExp(`(?<![\\w.-])${`${o}/${n}`.replace(/[.\\]/g, "\\$&")}#${num}(?!\\d)`, "i").test(said)); };
  const own = groups(pane, []).prs.filter((p) => linked(p) || says(p)).toSorted((a, b) => linked(b) - linked(a));
  return [...pr && !own.some(linked) ? [{ ...named, href: pr }] : [], ...own].map((p) => linked(p) ? { ...p, open: named.href, text: p.detail ? p.text : named.text || p.text } : p).slice(0, 8);
}

// The pull request `href` opens on GitHub (one of its tabs or commits, a query or a #comment too), as its own URL; else null.
export function prUrl(href) {
  try {
    const url = new URL(href), [, repo, number] = url.pathname.match(/^\/([^/]+\/[^/]+)\/pull\/(\d+)(?:\/(?:files|changes|commits|checks|conflicts)(?:\/[^/]+)?)?\/?$/) || [];
    return /^(www\.)?github\.com$/.test(url.host) && repo ? `https://github.com/${repo}/pull/${number}` : null;
  } catch { return null; }
}

// The link a question asks the user to open (a sign-in or device-login URL): the screen
// link the parser names as the question's own (question.link), and no other. The rest stay
// in Links: neither their order nor their shape says which one the question is about.
export function askLink(pane) {
  const href = pane?.question?.link; // looked for among all the screen's links, not only the newest few
  return (href && paneLinks({ links: (Array.isArray(pane?.links) ? pane.links : []).filter((link) => link?.href === href) })[0]) || null;
}
// Whether `link` is the PR at `url`, by the PR's own URL (case aside).
export const samePr = (link, url) => (prUrl(link.href) || link.href).toLowerCase() === url.toLowerCase();
