import { useEffect, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { api, errorText } from "../api/client";
import { useLoad } from "../api/hooks";
import { Badge } from "../ui/Badge";
import { Empty, ErrorBox, Loading } from "../ui/States";
import { useToast } from "../ui/Toast";
import { time } from "../ui/format";

interface SkillDetail {
  slug: string;
  version: string;
  name: string;
  text: string;
  sections: string[];
  lint: Lint;
  history: { version: string; hash: string; author: string; created_at: string; active: boolean }[];
}
interface Lint {
  ok: boolean;
  issues: { severity: "error" | "warning"; code: string; message: string }[];
}
interface PastTest {
  skill: string;
  used_in_that_decision: string[];
  per_agent: Record<string, { applies: boolean; sections: string[]; characters: number }>;
}

/** Minimal, safe markdown preview: headings, bullets and paragraphs only (everything else is shown as text). */
function Preview({ text }: { text: string }) {
  const body = text.replace(/^---[\s\S]*?---\s*/, "");
  return (
    <div aria-label="Preview">
      {body.split("\n").map((line, i) => {
        if (line.startsWith("## ")) return <h3 key={i}>{line.slice(3)}</h3>;
        if (line.startsWith("# ")) return <h2 key={i}>{line.slice(2)}</h2>;
        if (/^\s*[-*] /.test(line)) return <li key={i} style={{ marginLeft: "1.2rem" }}>{line.replace(/^\s*[-*] (\[[ x]\] )?/, "")}</li>;
        return line.trim() ? <p key={i}>{line}</p> : null;
      })}
    </div>
  );
}

export function SkillList() {
  const toast = useToast();
  const { data, error, loading, reload } = useLoad<{ items: { slug: string; name: string; active_version: string | null }[] }>((s) => api.get("/api/v1/skills", s));
  async function seed() {
    try {
      await api.post("/api/v1/skills/seed-library", {});
      toast("The starter library is installed.");
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  return (
    <div className="stack">
      <h1>Skills</h1>
      <p className="muted">Playbooks the AI reads. A skill can shape reasoning; it can never change order parameters or risk limits.</p>
      {error && <ErrorBox error={error} onRetry={reload} />}
      {loading && !data && <Loading what="Loading skills" />}
      {data && (
        <div className="card">
          {data.items.length === 0 ? (
            <Empty>
              No skills yet. <button onClick={() => void seed()}>Install the starter library</button>
            </Empty>
          ) : (
            <ul>
              {data.items.map((k) => (
                <li key={k.slug}>
                  <Link to={`/skills/${k.slug}`}>{k.name}</Link> <span className="mono muted">{k.slug}@{k.active_version}</span>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
      {data && data.items.length > 0 && <button onClick={() => void seed()}>Install any missing starter skills</button>}
      <Proposals />
    </div>
  );
}

function Proposals() {
  const toast = useToast();
  const { data, reload } = useLoad<{ items: { id: string; slug: string; summary: string; diff: string; proposed_by: string; evidence_trade_ids: string[] }[] }>((s) => api.get("/api/v1/skills/proposals", s));
  async function decide(id: string, kind: "approve" | "reject") {
    try {
      await api.post(`/api/v1/skills/proposals/${id}/${kind}`, {});
      toast(kind === "approve" ? "New skill version created and activated." : "Proposal rejected.");
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  if (!data || data.items.length === 0) return null;
  return (
    <section className="card" aria-label="Proposed skill changes">
      <h2>Changes proposed by the weekly review</h2>
      <p className="muted">Nothing changes until you approve it. Approving creates a new version; rolling back is one click.</p>
      {data.items.map((p) => (
        <div key={p.id} className="stack" style={{ marginBottom: "1rem" }}>
          <strong>{p.slug}</strong> — {p.summary} <span className="muted">(by {p.proposed_by}, {p.evidence_trade_ids.length} trades as evidence)</span>
          <pre className="code">{p.diff}</pre>
          <div className="row">
            <button className="primary" onClick={() => void decide(p.id, "approve")}>Approve as a new version</button>
            <button onClick={() => void decide(p.id, "reject")}>Reject</button>
          </div>
        </div>
      ))}
    </section>
  );
}

export function SkillEditor() {
  const { slug } = useParams();
  const navigate = useNavigate();
  const toast = useToast();
  const { data, error, loading, reload } = useLoad<SkillDetail>((s) => api.get(`/api/v1/skills/${slug}`, s), [slug]);
  const decisions = useLoad<{ items: { id: string; instrument: string; direction: string | null; created_at: string }[] }>((s) => api.get("/api/v1/decisions?limit=20", s));
  const [text, setText] = useState("");
  const [lint, setLint] = useState<Lint | null>(null);
  const [past, setPast] = useState<PastTest | null>(null);
  const [pastId, setPastId] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (data) {
      setText(data.text);
      setLint(data.lint);
    }
  }, [data]);
  // lint as you type (debounced): hostile or malformed text is refused before it can be saved
  useEffect(() => {
    if (!data || text === data.text) return;
    const id = window.setTimeout(() => {
      api.post<Lint>("/api/v1/skills/lint", { text }).then(setLint).catch(() => undefined);
    }, 350);
    return () => window.clearTimeout(id);
  }, [text, data]);

  if (loading && !data) return <Loading what="Loading skill" />;
  if (error && !data) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;
  const dirty = text !== data.text;

  async function saveVersion() {
    setBusy(true);
    try {
      const r = await api.post<{ version: string }>(`/api/v1/skills/${slug}/versions`, { text });
      toast(`Saved version ${r.version} and made it active.`);
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    } finally {
      setBusy(false);
    }
  }
  async function rollback(version?: string) {
    try {
      await api.post(`/api/v1/skills/${slug}/rollback`, version ? { version } : {});
      toast("Active version changed. The next decision uses it.");
      reload();
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }
  async function testOnPast() {
    try {
      setPast(await api.post<PastTest>(`/api/v1/skills/${slug}/test`, { decision_id: pastId, ...(dirty ? { text } : {}) }));
    } catch (e) {
      toast(errorText(e), "bad");
    }
  }

  return (
    <div className="stack">
      <p>
        <Link to="/skills" onClick={(e) => { e.preventDefault(); navigate("/skills"); }}>← All skills</Link>
      </p>
      <div className="row">
        <h1 style={{ margin: 0 }}>{data.name}</h1>
        <Badge tone="info">active {data.version}</Badge>
        {dirty && <Badge tone="warn">unsaved changes</Badge>}
      </div>
      <div className="grid cols-2">
        <section className="card" aria-label="Editor">
          <label>
            Skill text (markdown with a front-matter block)
            <textarea value={text} onChange={(e) => setText(e.target.value)} rows={22} spellCheck={false} aria-describedby="lint-result" />
          </label>
          <div id="lint-result" aria-live="polite">
            {lint && (lint.issues.length === 0 ? <Badge tone="ok">lint passed</Badge> : lint.issues.map((i, n) => (
              <p key={n} className={`badge ${i.severity === "error" ? "bad" : "warn"}`} style={{ display: "flex" }}>
                {i.severity}: {i.message}
              </p>
            )))}
          </div>
          <p className="muted">Bump the <code>version:</code> line before saving: versions only ever go up, and old ones are kept.</p>
          <div className="row">
            <button className="primary" disabled={!dirty || busy || lint?.ok === false} onClick={() => void saveVersion()}>
              Save as a new version
            </button>
            <button disabled={!dirty} onClick={() => setText(data.text)}>Discard changes</button>
          </div>
          {lint?.ok === false && <span className="reason">Saving is disabled while the lint has errors.</span>}
        </section>
        <section className="card" aria-label="Preview">
          <h2>Preview</h2>
          <Preview text={text} />
        </section>
      </div>
      <div className="grid cols-2">
        <section className="card" aria-label="Version history">
          <h2>Version history</h2>
          <table>
            <thead>
              <tr>
                <th scope="col">Version</th>
                <th scope="col">By</th>
                <th scope="col">When</th>
                <th scope="col" />
              </tr>
            </thead>
            <tbody>
              {data.history.map((h) => (
                <tr key={h.version}>
                  <td>
                    {h.version} {h.active && <Badge tone="ok">active</Badge>}
                  </td>
                  <td>{h.author}</td>
                  <td>{time(h.created_at)}</td>
                  <td>{!h.active && <button onClick={() => void rollback(h.version)}>Make active</button>}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <button onClick={() => void rollback()}>Roll back one version</button>
        </section>
        <section className="card" aria-label="Test on a past signal">
          <h2>Test on a past signal</h2>
          <p className="muted">See exactly which parts of this skill each agent would have received for a past decision. No model is called and nothing is saved.</p>
          <div className="row">
            <select value={pastId} onChange={(e) => setPastId(e.target.value)} aria-label="Past decision">
              <option value="">choose a decision…</option>
              {decisions.data?.items.map((d) => (
                <option key={d.id} value={d.id}>
                  {time(d.created_at)} {d.instrument} {d.direction ?? ""}
                </option>
              ))}
            </select>
            <button disabled={!pastId} onClick={() => void testOnPast()}>
              Test {dirty ? "my draft" : "the active version"}
            </button>
          </div>
          {past && (
            <table>
              <caption>
                {past.skill} (that decision used {past.used_in_that_decision.join(", ") || "no skill"})
              </caption>
              <tbody>
                {Object.entries(past.per_agent).map(([agent, v]) => (
                  <tr key={agent}>
                    <th scope="row">{agent}</th>
                    <td>{v.applies ? v.sections.join(", ") : "not applicable"}</td>
                    <td>{v.characters} chars</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>
      </div>
    </div>
  );
}
