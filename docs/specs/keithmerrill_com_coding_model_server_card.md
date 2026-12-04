# keithmerrill.com: the Projects page shows the Coding Model Server, with links to its repository

Jira: DEV-982, epic DEV-447. Repo `keithmerrill-com`, `main` = `1554cc8` ("Merge pull
request #1 from keithmerrilliv/DEV-950-next-16.4.4"). Every fact below was read from that
commit.

A reference implementation of exactly the edits below was checked before this spec was
written:

- It ran through this pipeline's sandboxed vitest command, on a workspace holding only the
  six files in the change surface: 7 of 7 tests passed.
- The two new test files run against unmodified `main` code fail exactly C2, C3 and C5.
- On the full tree, all 15 tests pass, and `tsc --noEmit`, `eslint` and `next build` are clean.
- The built `/projects` page contains the new card and both links.

Do not re-derive the expected values.

This is the second spec for this repository. The first was DEV-300, `spec_0c2093f3`.

## Context

keithmerrill.com is a two-page Next.js 16 site (App Router, React 19, Tailwind CSS v4).
TypeScript throughout; imports use the `@/` alias for the repo root.

- The Projects page, `app/projects/page.tsx`, renders `data/projects.ts`'s `projects` array
  as cards (`components/ProjectCard.tsx`), in two sections: `category: "professional"`, then
  `category: "personal"` under the heading "Personal & Academic".
- Array order is display order.

**What changes.** The Coding Model Server, the author's open-source multi-agent coding
pipeline, gets a card. It is the first personal project, ahead of the thesis. The card
links to the GitHub repository and its releases page.

**Why the card needs code.** Cards cannot show links today. DEV-300 removed the unused
`ProjectLink` type, the optional `links` field and the card's link list, because no project
used them. This spec brings all three back, with the same markup DEV-300 removed, now that
a project uses them.

**Why a vitest config file.** Two facts combine:

- The pipeline runs the tests in a sandbox that holds only the change-surface files and the
  installed `node_modules`; there is no `tsconfig.json` in it.
- Without one, esbuild compiles JSX with the classic transform.

So any component test fails with `ReferenceError: React is not defined`. This was observed
in the reference run. `vitest.config.mts` names the automatic runtime, which is what
`tsconfig.json` (`"jsx": "react-jsx"`) gives Next.js. The existing
`lib/treeGeometry.test.ts` is unaffected: it still passes on the full tree with the config
present.

## Required change

### `data/projects.ts` (modified: three anchored edits)

1. The file opens with `export type Project = {`. Insert these five lines before that line,
at the very top of the file:

```ts
export type ProjectLink = {
  label: string;
  url: string;
};

```

2. Inside `export type Project`, directly after the line `  highlights?: string[];`, insert
the line:

```ts
  links?: ProjectLink[];
```

3. In the `projects` array, directly before the entry that begins

```ts
  {
    slug: "mcgill-l-systems-thesis",
```

insert this entry, exactly. It is the card's content; do not reword it.

```ts
  {
    slug: "coding-model-server",
    title: "Coding Model Server",
    role: "Creator — AI Agents & Developer Tooling",
    company: "Open source (MIT)",
    years: "2026",
    stack: ["Python", "FastAPI", "llama.cpp", "SQLite", "Swift", "Xcode"],
    summary:
      "A self-hosted multi-agent coding pipeline. Open-weight models running on local hardware take a written spec through planning, design, implementation, testing and review, stop at review gates for a human decision, and deliver the result as a branch.",
    highlights: [
      "Built on the assumption that the agents will be wrong: every attempt is compiled and tested before a person is asked to review it",
      "Serves mixture-of-experts models far larger than its 16 GB GPU through llama.cpp, keeping the experts in system RAM",
      "Builds and tests Swift and Metal projects on a Mac runner, and Python and TypeScript projects in a sandbox",
      "Has delivered changes to this website and to its own source code",
    ],
    links: [
      { label: "GitHub", url: "https://github.com/keithmerrilliv/coding-model-server" },
      { label: "Releases", url: "https://github.com/keithmerrilliv/coding-model-server/releases" },
    ],
    category: "personal",
  },
```

Nothing else in the file changes. The array is the site's content: do not rewrite,
reorder or reformat the other entries.

### `components/ProjectCard.tsx` (modified: one anchored insertion)

The file ends its JSX with the stack list's closing tag followed by the article's:

```tsx
      </ul>
    </article>
```

That two-line sequence occurs exactly once. Between those two lines, insert:

```tsx
      {project.links && project.links.length > 0 && (
        <ul className="mt-4 flex flex-wrap gap-3 font-mono text-xs">
          {project.links.map((l) => (
            <li key={l.url}>
              <a
                href={l.url}
                target="_blank"
                rel="noopener noreferrer"
                className="text-emerald-300/80 hover:text-emerald-200"
              >
                {l.label} →
              </a>
            </li>
          ))}
        </ul>
      )}
```

Nothing else in the file changes. Its `import type { Project } from "@/data/projects";`
stays exactly as it is.

### `vitest.config.mts` (new)

Exactly this content:

```ts
import { defineConfig } from "vitest/config";

// The pipeline runs these tests in a sandbox that holds only the files a spec
// changes, without tsconfig.json, so esbuild would fall back to the classic
// JSX transform and every component test would fail with "React is not
// defined". Naming the automatic runtime here makes both environments compile
// JSX the way Next.js does.
export default defineConfig({
  esbuild: { jsx: "automatic" },
});
```

### `data/projects.test.ts` (new)

Exactly this content:

```ts
import { describe, expect, it } from "vitest";
import { projects } from "./projects";

const REPO = "https://github.com/keithmerrilliv/coding-model-server";

describe("projects", () => {
  it("C1: every slug is unique", () => {
    const slugs = projects.map((p) => p.slug);
    expect(new Set(slugs).size).toBe(slugs.length);
  });

  it("C2: the coding-model-server is the first personal project", () => {
    const personal = projects.filter((p) => p.category === "personal");
    expect(personal[0]?.slug).toBe("coding-model-server");
  });

  it("C3: the coding-model-server links to its repository and releases", () => {
    const project = projects.find((p) => p.slug === "coding-model-server");
    expect(project?.links?.map((l) => l.url)).toEqual([REPO, `${REPO}/releases`]);
    expect(project?.links?.map((l) => l.label)).toEqual(["GitHub", "Releases"]);
  });

  it("C4: every link is https and labelled", () => {
    for (const project of projects) {
      for (const link of project.links ?? []) {
        expect(link.url.startsWith("https://")).toBe(true);
        expect(link.label.trim().length).toBeGreaterThan(0);
      }
    }
  });
});
```

### `components/ProjectCard.test.tsx` (new)

Exactly this content. The first line selects jsdom for this file. Queries go through
`container` because vitest runs without globals, so Testing Library's automatic cleanup
is not registered and `screen` would see earlier renders.

```tsx
// @vitest-environment jsdom

import { describe, expect, it } from "vitest";
import { render } from "@testing-library/react";
import type { Project } from "../data/projects";
import { ProjectCard } from "./ProjectCard";

const base: Project = {
  slug: "example",
  title: "Example",
  role: "Role",
  company: "Company",
  years: "2026",
  stack: ["TypeScript"],
  summary: "Summary.",
  category: "personal",
};

describe("ProjectCard", () => {
  it("C5: renders each link as an external anchor, in order", () => {
    const { container } = render(
      <ProjectCard
        project={{
          ...base,
          links: [
            { label: "GitHub", url: "https://github.com/example/repo" },
            { label: "Releases", url: "https://github.com/example/repo/releases" },
          ],
        }}
      />,
    );
    const anchors = Array.from(container.querySelectorAll("a"));
    expect(anchors.map((a) => a.getAttribute("href"))).toEqual([
      "https://github.com/example/repo",
      "https://github.com/example/repo/releases",
    ]);
    expect(anchors.map((a) => a.textContent)).toEqual(["GitHub →", "Releases →"]);
    for (const a of anchors) {
      expect(a.getAttribute("target")).toBe("_blank");
      expect(a.getAttribute("rel")).toBe("noopener noreferrer");
    }
  });

  it("C6: renders no anchor for a project without links", () => {
    const { container } = render(<ProjectCard project={base} />);
    expect(container.querySelectorAll("a")).toHaveLength(0);
  });

  it("C7: renders no anchor for an empty links list", () => {
    const { container } = render(<ProjectCard project={{ ...base, links: [] }} />);
    expect(container.querySelectorAll("a")).toHaveLength(0);
  });
});
```

### `package.json` (whole file, content identical to `main`)

Emit exactly this. It carries no change. It is in the change surface only because the
sandbox installs `node_modules` from a `package.json` among the spec's files, and the
tests cannot run without it.

```json
{
  "name": "keithmerrill.com",
  "version": "0.1.0",
  "private": true,
  "scripts": {
    "dev": "next dev",
    "build": "next build",
    "start": "next start",
    "lint": "eslint",
    "test": "vitest run"
  },
  "dependencies": {
    "@react-three/drei": "^10.7.7",
    "@react-three/fiber": "^9.6.0",
    "next": "16.4.4",
    "react": "19.2.4",
    "react-dom": "19.2.4",
    "three": "^0.183.2"
  },
  "devDependencies": {
    "@tailwindcss/postcss": "^4",
    "@testing-library/dom": "^10.4.2",
    "@testing-library/react": "^16.3.3",
    "@types/node": "^20",
    "@types/react": "^19",
    "@types/react-dom": "^19",
    "@types/three": "^0.183.1",
    "eslint": "^9",
    "eslint-config-next": "16.4.4",
    "jsdom": "^27.4.0",
    "tailwindcss": "^4",
    "typescript": "^5",
    "vitest": "^3.2.7"
  }
}
```

## Change surface

The two modified files and `package.json` were verified to exist at `main`. The three new
ones (`vitest.config.mts`, `data/projects.test.ts`, `components/ProjectCard.test.tsx`) were
verified NOT to exist. The plan's implement phase lists exactly these six as outputs.

| Path | Change |
| --- | --- |
| `data/projects.ts` | modified (three anchored edits) |
| `components/ProjectCard.tsx` | modified (one anchored insertion) |
| `vitest.config.mts` | new |
| `data/projects.test.ts` | new |
| `components/ProjectCard.test.tsx` | new |
| `package.json` | whole file, identical to main |

Each anchor quoted above occurs exactly once in its file at `main`. The protected files
below are served read-only. Do not edit them.

**Not in this spec:**

- `README.md` is not changed.
- `package-lock.json` must not be written.
- No other page, component or style changes. The card's look comes from the existing
  `ProjectCard` classes.

## Acceptance criteria

A green build is NOT sufficient; the tests are the gate. On `main` code, C2, C3 and C5
fail. C1, C4, C6 and C7 pass on `main` and guard against regressions.

1. **C1:** every `slug` in `projects` is unique.
2. **C2:** the first project with `category: "personal"` has slug `coding-model-server`.
3. **C3:** that project's links are, in order, `GitHub` →
   `https://github.com/keithmerrilliv/coding-model-server` and `Releases` →
   `https://github.com/keithmerrilliv/coding-model-server/releases`.
4. **C4:** every link of every project is `https://` and has a non-blank label.
5. **C5:** `ProjectCard` renders each link as an anchor with that `href`, text
   `<label> →`, `target="_blank"` and `rel="noopener noreferrer"`, in array order.
6. **C6:** a project without `links` renders no anchor.
7. **C7:** a project with `links: []` renders no anchor.
8. The whole suite passes under `vitest run`. In the pipeline's sandbox that is 7 tests
   (the change-surface files only). On the full tree at merge it is 15, including the
   untouched `lib/treeGeometry.test.ts` (8).

## test_strategy

- framework: vitest
- required: true
- repo: keithmerrill-com
- base_ref: main
- protected_paths:
  - lib/lsystem.ts
  - lib/treeGeometry.ts
  - lib/treeGeometry.test.ts
  - app/layout.tsx
  - app/page.tsx
  - app/projects/page.tsx
  - components/LSystemHero.tsx
  - components/LSystemHeroClient.tsx
  - components/Nav.tsx
  - tsconfig.json
  - next.config.ts

## Constraints

- TypeScript only, in the repo's existing style: double quotes, semicolons, two-space
  indent, trailing commas in multi-line literals.
- No new dependencies of any kind; `package.json` is emitted unchanged.
- No `package-lock.json`, no `tsconfig.json` change, no setup file, and no config besides
  `vitest.config.mts`.
- `ProjectCard.tsx` keeps importing `Project` with `import type`.
- The tests import only relative paths, `vitest`, and `@testing-library/react`. Never `@/…`:
  the sandbox has no alias config.
- Reuse the link markup exactly as given; it is the markup DEV-300 removed, in the
  card's existing palette.

## Risks

- **A component test without `vitest.config.mts`** fails with `React is not defined` in
  the sandbox (observed). The config is not optional.
- **`screen` queries** see every earlier render in the file, because automatic cleanup is
  not registered without vitest globals. Query through `container`.
- **The normalizer exact-pins ranges in a `package.json` it touches** (DEV-898), which
  would turn `^3.2.7` into `3.2.7` and so on. At merge the operator keeps `main`'s
  `package.json`; the delivered one exists only for the sandbox.
- **Rewriting `data/projects.ts`.** The three insertions are the whole change; the other
  eight entries must come through byte for byte.

## Operator notes (not for the pipeline)

**Before submitting:**

- fast-forward the runner's clone on the MacBook Pro (`~/Dev/keithmerrill.com`, at
  `c6bf342`) to `1554cc8`;
- push `1554cc8` to the delivery mirror's `main` (`/srv/git/keithmerrill.com.git`, at
  `c6bf342`).

**At merge:**

- merge `pipeline/<spec_id>` into `main` keeping `main`'s `package.json`;
- run `npm test`, `npx tsc --noEmit`, `npx eslint` and `npm run build`;
- Keith pushes GitHub `main`, which deploys to Vercel.

A reference implementation is committed as `c8635c7` on the local branch
`DEV-982-reference` in `~/Dev/dev982/site`.
