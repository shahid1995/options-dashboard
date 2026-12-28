"use client";
/**
 * My Strategies (/strategies)
 *
 * Find, manage and reuse saved strategies. Every action here is backed by the
 * existing strategy-template API (GET/PUT/duplicate/delete /paper/templates).
 * No performance or win-rate statistic is invented — template metadata is not
 * trade performance.
 */
import { useEffect, useMemo, useState, useCallback } from "react";
import {
  getStatus,
  getStrategyTemplates,
  updateStrategyTemplate,
  duplicateStrategyTemplate,
  deleteStrategyTemplate,
  isAuthError,
} from "@/lib/api";
import { captureSessionFromUrl } from "@/lib/session";
import { C, useIsMobile, SessionExpired } from "@/lib/ui";
import PageHeader from "@/components/app/PageHeader";
import Icon from "@/components/app/NavIcons";
import { LoadingState, EmptyState, ErrorState, Notice } from "@/components/app/DataState";

const cardStyle = {
  background: C.surface,
  border: `1px solid ${C.border}`,
  borderRadius: 12,
  padding: 16,
  minWidth: 0,
};

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short", year: "numeric" });
}

function legCount(template) {
  const legs = template?.legs ?? template?.definition?.legs ?? [];
  return Array.isArray(legs) ? legs.length : 0;
}

function StrategyCard({ t, onLoadInLab, onDuplicate, onRename, onDelete, busy }) {
  return (
    <article style={cardStyle}>
      <div style={{ display: "flex", justifyContent: "space-between", gap: 10, alignItems: "flex-start" }}>
        <div style={{ minWidth: 0 }}>
          <h2 style={{ fontSize: 15, fontWeight: 700, margin: 0, color: C.text, overflow: "hidden", textOverflow: "ellipsis" }}>
            {t.name || "Untitled strategy"}
          </h2>
          <div style={{ fontSize: 11.5, color: C.muted, marginTop: 4 }}>
            {t.symbol || "—"} · {legCount(t)} leg{legCount(t) === 1 ? "" : "s"}
          </div>
        </div>
        <a
          href={`/paper?template=${encodeURIComponent(t.id)}`}
          onClick={onLoadInLab}
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 6,
            fontSize: 12,
            fontWeight: 700,
            color: C.gold,
            textDecoration: "none",
            border: `1px solid rgba(201,161,90,0.4)`,
            borderRadius: 8,
            padding: "6px 11px",
            whiteSpace: "nowrap",
          }}
        >
          Load in Lab
        </a>
      </div>

      <div style={{ display: "flex", gap: 14, marginTop: 12, fontSize: 11.5, color: C.faint, flexWrap: "wrap" }}>
        <span>Created {fmtDate(t.created_at)}</span>
        {t.updated_at ? <span>Updated {fmtDate(t.updated_at)}</span> : null}
      </div>

      <div style={{ display: "flex", gap: 8, marginTop: 14, flexWrap: "wrap" }}>
        <button type="button" disabled={busy} onClick={onDuplicate} style={btn}>
          Duplicate
        </button>
        <button type="button" disabled={busy} onClick={onRename} style={btn}>
          Rename
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={onDelete}
          style={{ ...btn, color: C.red, borderColor: "rgba(228,90,90,0.4)" }}
        >
          Delete
        </button>
      </div>
    </article>
  );
}

const btn = {
  fontSize: 12,
  fontWeight: 600,
  color: C.text,
  background: C.surface2,
  border: `1px solid ${C.border}`,
  borderRadius: 8,
  padding: "6px 12px",
  cursor: "pointer",
  fontFamily: "inherit",
};

export default function MyStrategiesPage() {
  const isMobile = useIsMobile();
  const [loggedIn, setLoggedIn] = useState(null);
  const [sessionExpired, setSessionExpired] = useState(false);

  const [templates, setTemplates] = useState(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [query, setQuery] = useState("");
  const [busyId, setBusyId] = useState(null);
  const [notice, setNotice] = useState(null);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const data = await getStrategyTemplates();
      const list = Array.isArray(data) ? data : data?.templates ?? [];
      setTemplates(list);
      setError(null);
    } catch (e) {
      if (isAuthError(e)) {
        setSessionExpired(true);
        return;
      }
      setError(e.message || "Could not load saved strategies");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    captureSessionFromUrl();
    getStatus()
      .then((s) => setLoggedIn(!!s.logged_in))
      .catch((e) => {
        if (isAuthError(e)) setSessionExpired(true);
        setLoggedIn(false);
      });
  }, []);

  useEffect(() => {
    if (loggedIn) load();
  }, [loggedIn, load]);

  const filtered = useMemo(() => {
    const list = templates || [];
    const q = query.trim().toLowerCase();
    if (!q) return list;
    return list.filter((t) =>
      [t.name, t.symbol, t.description].filter(Boolean).join(" ").toLowerCase().includes(q)
    );
  }, [templates, query]);

  const handleDuplicate = async (t) => {
    setBusyId(t.id);
    setNotice(null);
    try {
      await duplicateStrategyTemplate(t.id, `${t.name || "Strategy"} (copy)`);
      setNotice({ text: `Duplicated "${t.name}".`, tone: "positive" });
      await load();
    } catch (e) {
      if (isAuthError(e)) return setSessionExpired(true);
      setNotice({ text: e.message || "Could not duplicate this strategy.", tone: "negative" });
    } finally {
      setBusyId(null);
    }
  };

  const handleRename = async (t) => {
    const next = typeof window !== "undefined" ? window.prompt("New strategy name", t.name || "") : null;
    if (!next || next.trim() === "" || next.trim() === t.name) return;
    setBusyId(t.id);
    setNotice(null);
    try {
      await updateStrategyTemplate(t.id, { name: next.trim(), symbol: t.symbol });
      setNotice({ text: "Strategy renamed.", tone: "positive" });
      await load();
    } catch (e) {
      if (isAuthError(e)) return setSessionExpired(true);
      setNotice({ text: e.message || "Could not rename this strategy.", tone: "negative" });
    } finally {
      setBusyId(null);
    }
  };

  const handleDelete = async (t) => {
    const ok = typeof window !== "undefined" ? window.confirm(`Delete "${t.name || "this strategy"}"? This cannot be undone.`) : false;
    if (!ok) return;
    setBusyId(t.id);
    setNotice(null);
    try {
      await deleteStrategyTemplate(t.id);
      setNotice({ text: "Strategy deleted.", tone: "positive" });
      await load();
    } catch (e) {
      if (isAuthError(e)) return setSessionExpired(true);
      setNotice({ text: e.message || "Could not delete this strategy.", tone: "negative" });
    } finally {
      setBusyId(null);
    }
  };

  if (loggedIn === null) return <LoadingState message="Checking your session…" />;
  if (sessionExpired) return <SessionExpired />;
  if (loggedIn === false) {
    return <ErrorState title="You are not signed in" message="Sign in to StrikeNova to open your strategy library." />;
  }

  return (
    <div>
      <PageHeader
        eyebrow="Strategy library"
        title="My Strategies"
        purpose="Find, manage and reuse the strategies you have saved."
        isMobile={isMobile}
        actions={
          <a
            href="/paper"
            style={{
              display: "inline-flex",
              alignItems: "center",
              gap: 8,
              fontSize: 12.5,
              fontWeight: 700,
              color: "#0B0E14",
              background: C.gold,
              borderRadius: 8,
              padding: "9px 16px",
              textDecoration: "none",
            }}
          >
            <Icon name="plus" size={15} color="#0B0E14" />
            Build a strategy
          </a>
        }
      />

      {notice ? (
        <div style={{ marginBottom: 14 }}>
          <Notice tone={notice.tone} onDismiss={() => setNotice(null)}>
            {notice.text}
          </Notice>
        </div>
      ) : null}

      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 16, flexWrap: "wrap" }}>
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search saved strategies…"
          aria-label="Search saved strategies"
          style={{
            flex: "1 1 240px",
            minWidth: 200,
            background: C.surface,
            color: C.text,
            border: `1px solid ${C.border}`,
            borderRadius: 8,
            padding: "9px 12px",
            fontSize: 13,
            fontFamily: "inherit",
          }}
        />
        {templates ? (
          <span style={{ fontSize: 12, color: C.muted }}>
            {filtered.length} of {templates.length} shown
          </span>
        ) : null}
      </div>

      {loading ? (
        <LoadingState message="Loading saved strategies…" />
      ) : error ? (
        <ErrorState message={error} onRetry={load} />
      ) : filtered.length === 0 ? (
        <div style={{ ...cardStyle, padding: 8 }}>
          <EmptyState
            icon="strategies"
            title={query ? "No strategies match your search" : "Build your first strategy"}
            message={
              query
                ? "Try a different name or symbol."
                : "Design a strategy in Strategy Lab and save it to reuse here."
            }
            action={
              query ? null : (
                <a
                  href="/paper"
                  style={{
                    marginTop: 8,
                    display: "inline-flex",
                    alignItems: "center",
                    gap: 8,
                    fontSize: 12.5,
                    fontWeight: 700,
                    color: "#0B0E14",
                    background: C.gold,
                    borderRadius: 8,
                    padding: "9px 16px",
                    textDecoration: "none",
                  }}
                >
                  Open Strategy Lab
                </a>
              )
            }
          />
        </div>
      ) : (
        <div
          style={{
            display: "grid",
            gridTemplateColumns: isMobile ? "1fr" : "repeat(auto-fill, minmax(320px, 1fr))",
            gap: 14,
          }}
        >
          {filtered.map((t) => (
            <StrategyCard
              key={t.id}
              t={t}
              busy={busyId === t.id}
              onLoadInLab={() => {}}
              onDuplicate={() => handleDuplicate(t)}
              onRename={() => handleRename(t)}
              onDelete={() => handleDelete(t)}
            />
          ))}
        </div>
      )}
    </div>
  );
}
