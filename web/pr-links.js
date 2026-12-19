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
    return [{ href: `https://github.com/${pr.repo}/pull/${pr.number}`,
      text: title || ref, ...(title ? { detail: ref } : {}),
      state: { MERGED: "Merged", CLOSED: "Closed" }[pr.state] || (pr.draft ? "Draft" : "Open") }];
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

// A pull request's identity in a link to it: a fragment (a review comment) is the same PR.
export const prKey = (href) => href.split("#")[0].toLowerCase();

// The pull requests a question is about: the pane's one it links, then each the parser says
// it asks about (asked_prs: question.prs looked up), as the pane tracks it, else a plain row.
export function askPrs(pane) {
  const offered = askLink(pane), key = (pr) => prKey(pr.href), link = offered && prKey(offered.href); // its PR's row stands for it
  const tracked = new Map(groups(pane, []).prs.map((pr) => [key(pr), pr]));
  const named = groups({ prs: pane?.asked_prs }, []).prs.map(({ state, ...pr }) => tracked.get(key(pr)) || pr);
  const rows = [...tracked.has(link) ? [tracked.get(link)] : [], ...named.slice(0, 8)].toSorted((a, b) => (key(b) === link) - (key(a) === link));
  return [...new Map(rows.map((pr) => [key(pr), pr])).values()];
}

// The link a question asks the user to open (a sign-in or device-login URL): the screen
// link the parser names as the question's own (question.link), else the first link the
// screen offers, since an asking pane's links are what it asks you to open.
export function askLink(pane) {
  const href = pane?.question?.link, links = paneLinks({ links: pane?.links });
  return (href ? links.find((link) => link.href === href) : links[0]) || null;
}
