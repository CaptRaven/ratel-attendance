import { useState, useEffect, useCallback } from "react";
import { Clock, CheckCircle2, XCircle, RefreshCw, User as UserIcon, Calendar } from "lucide-react";
import { api } from "@/lib/api";
import { theme } from "@/lib/theme";

interface OvertimeRequest {
  id: string;
  employee_id: string;
  employee_name: string;
  date: string;
  start_time: string;
  end_time: string;
  hours: number;
  reason: string;
  status: "pending" | "approved" | "rejected";
  requested_at: string;
  rejection_reason?: string | null;
}

type Filter = "pending" | "approved" | "rejected" | "all";

const STATUS_STYLES: Record<string, { bg: string; fg: string }> = {
  approved: { bg: theme.successSoft, fg: "#14532d" },
  rejected: { bg: theme.dangerSoft, fg: "#991b1b" },
  pending: { bg: theme.warningSoft, fg: "#92400e" },
};

export default function Overtime() {
  const [requests, setRequests] = useState<OvertimeRequest[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState<Filter>("pending");
  const [rejectId, setRejectId] = useState<string | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [actionLoading, setActionLoading] = useState<string | null>(null);

  const fetchRequests = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await api.get("/api/v1/admin/overtime", {
        params: filter !== "all" ? { status: filter } : {},
      });
      setRequests(res.data);
    } catch {
      setError("Failed to load overtime requests.");
    } finally {
      setLoading(false);
    }
  }, [filter]);

  useEffect(() => { fetchRequests(); }, [fetchRequests]);

  const approve = async (id: string) => {
    setActionLoading(id);
    try {
      await api.post(`/api/v1/admin/overtime/approve/${id}`);
      await fetchRequests();
    } catch {
      setError("Failed to approve request.");
    } finally {
      setActionLoading(null);
    }
  };

  const reject = async (id: string) => {
    if (!rejectReason.trim()) return;
    setActionLoading(id);
    try {
      await api.post(`/api/v1/admin/overtime/reject/${id}`, {
        rejection_reason: rejectReason.trim(),
      });
      setRejectId(null);
      setRejectReason("");
      await fetchRequests();
    } catch {
      setError("Failed to reject request.");
    } finally {
      setActionLoading(null);
    }
  };

  const pendingCount = requests.filter((r) => r.status === "pending").length;

  return (
    <div style={{ padding: "32px", fontFamily: "'SF Pro Display', -apple-system, sans-serif" }}>
      {/* Header */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "16px", flexWrap: "wrap", marginBottom: "28px" }}>
        <div>
          <h1 style={{ fontSize: "22px", fontWeight: 700, color: theme.text, margin: 0 }}>
            Overtime Requests
            {pendingCount > 0 && filter !== "pending" && (
              <span style={{
                marginLeft: "10px", fontSize: "12px", fontWeight: 700,
                background: theme.warningSoft, color: "#92400e",
                padding: "2px 8px", borderRadius: "999px",
              }}>{pendingCount} pending</span>
            )}
          </h1>
          <p style={{ color: theme.textMuted, fontSize: "13px", margin: "4px 0 0" }}>
            Review and approve staff overtime before it commences
          </p>
        </div>
        <button
          onClick={fetchRequests}
          style={{
            display: "flex", alignItems: "center", gap: "6px",
            background: "transparent", border: `1px solid ${theme.panelBorder}`,
            color: theme.textMuted, borderRadius: "8px",
            padding: "8px 14px", fontSize: "13px", cursor: "pointer",
          }}
        >
          <RefreshCw size={14} />
          Refresh
        </button>
      </div>

      {/* Filter tabs */}
      <div style={{
        display: "flex", gap: "4px", marginBottom: "24px",
        background: theme.pageAlt, borderRadius: "10px",
        padding: "4px", width: "fit-content",
      }}>
        {(["pending", "approved", "rejected", "all"] as Filter[]).map((f) => (
          <button
            key={f}
            onClick={() => setFilter(f)}
            style={{
              padding: "7px 16px", borderRadius: "8px", fontSize: "13px", fontWeight: 600,
              cursor: "pointer", border: "none", textTransform: "capitalize",
              background: filter === f ? theme.panelStrong : "transparent",
              color: filter === f ? theme.text : theme.textMuted,
              boxShadow: filter === f ? "0 1px 4px rgba(12, 54, 110, 0.1)" : "none",
            }}
          >
            {f}
          </button>
        ))}
      </div>

      {error && (
        <div style={{
          background: theme.dangerSoft, color: "#991b1b", padding: "12px 16px",
          borderRadius: "8px", marginBottom: "16px", fontSize: "13px",
        }}>
          {error}
        </div>
      )}

      {loading ? (
        <div style={{ textAlign: "center", padding: "60px", color: theme.textMuted, fontSize: "14px" }}>
          Loading...
        </div>
      ) : requests.length === 0 ? (
        <div style={{ textAlign: "center", padding: "60px", color: theme.textMuted }}>
          <Clock size={40} style={{ opacity: 0.3, marginBottom: "12px" }} />
          <p style={{ fontSize: "14px", margin: 0 }}>
            No {filter !== "all" ? filter : ""} overtime requests
          </p>
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
          {requests.map((r) => {
            const badge = STATUS_STYLES[r.status] ?? STATUS_STYLES.pending;
            return (
              <div
                key={r.id}
                style={{
                  background: theme.panelStrong,
                  border: `1px solid ${theme.panelBorder}`,
                  borderRadius: "12px",
                  padding: "20px 24px",
                }}
              >
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", flexWrap: "wrap", gap: "12px" }}>
                  {/* Left: details */}
                  <div style={{ display: "flex", flexDirection: "column", gap: "6px", minWidth: 0 }}>
                    <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                      <UserIcon size={15} color={theme.textMuted} />
                      <span style={{ fontWeight: 700, fontSize: "14px", color: theme.text }}>{r.employee_name}</span>
                      <span style={{ fontSize: "12px", color: theme.textMuted }}>· {r.employee_id}</span>
                    </div>
                    <div style={{ display: "flex", alignItems: "center", gap: "16px", flexWrap: "wrap", fontSize: "13px", color: theme.textMuted }}>
                      <span style={{ display: "flex", alignItems: "center", gap: "5px" }}>
                        <Calendar size={13} />
                        {new Date(r.date).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" })}
                      </span>
                      <span style={{ display: "flex", alignItems: "center", gap: "5px", fontVariantNumeric: "tabular-nums" }}>
                        <Clock size={13} />
                        {r.start_time} – {r.end_time} ({r.hours}h)
                      </span>
                    </div>
                    <div style={{
                      fontSize: "13px", color: theme.text, background: theme.pageAlt,
                      padding: "6px 10px", borderRadius: "6px", marginTop: "2px",
                    }}>
                      <span style={{ color: theme.textMuted }}>Reason: </span>{r.reason}
                    </div>
                    {r.rejection_reason && (
                      <div style={{ fontSize: "12px", color: "#991b1b", marginTop: "2px" }}>
                        Rejected: {r.rejection_reason}
                      </div>
                    )}
                  </div>

                  {/* Right: status + actions */}
                  <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: "10px" }}>
                    <span style={{
                      fontSize: "11px", fontWeight: 700, textTransform: "uppercase",
                      letterSpacing: "0.05em", padding: "3px 10px", borderRadius: "999px",
                      background: badge.bg, color: badge.fg,
                    }}>
                      {r.status}
                    </span>

                    {r.status === "pending" && (
                      <div style={{ display: "flex", gap: "8px" }}>
                        <button
                          onClick={() => approve(r.id)}
                          disabled={actionLoading === r.id}
                          style={{
                            display: "flex", alignItems: "center", gap: "5px",
                            background: "#15803d", color: "#ffffff", border: "none",
                            borderRadius: "7px", padding: "7px 14px", fontSize: "12px",
                            fontWeight: 600, cursor: "pointer",
                            opacity: actionLoading === r.id ? 0.6 : 1,
                          }}
                        >
                          <CheckCircle2 size={13} /> Approve
                        </button>
                        <button
                          onClick={() => { setRejectId(r.id); setRejectReason(""); }}
                          disabled={actionLoading === r.id}
                          style={{
                            display: "flex", alignItems: "center", gap: "5px",
                            background: "#b91c1c", color: "#ffffff", border: "none",
                            borderRadius: "7px", padding: "7px 14px", fontSize: "12px",
                            fontWeight: 600, cursor: "pointer",
                            opacity: actionLoading === r.id ? 0.6 : 1,
                          }}
                        >
                          <XCircle size={13} /> Reject
                        </button>
                      </div>
                    )}
                  </div>
                </div>

                {/* Reject reason input */}
                {rejectId === r.id && (
                  <div style={{ marginTop: "14px", display: "flex", gap: "8px", alignItems: "flex-end", flexWrap: "wrap" }}>
                    <div style={{ flex: 1, minWidth: "200px" }}>
                      <label
                        htmlFor={`reject-reason-${r.id}`}
                        style={{ fontSize: "12px", color: theme.textMuted, display: "block", marginBottom: "4px" }}
                      >
                        Reason for rejection
                      </label>
                      <input
                        id={`reject-reason-${r.id}`}
                        autoFocus
                        value={rejectReason}
                        onChange={(e) => setRejectReason(e.target.value)}
                        placeholder="Enter reason..."
                        style={{
                          width: "100%", padding: "8px 12px", borderRadius: "7px",
                          border: `1px solid ${theme.panelBorder}`, fontSize: "13px",
                          background: theme.panelStrong, color: theme.text, boxSizing: "border-box",
                        }}
                      />
                    </div>
                    <button
                      onClick={() => reject(r.id)}
                      disabled={!rejectReason.trim() || actionLoading === r.id}
                      style={{
                        background: "#b91c1c", color: "#ffffff", border: "none",
                        borderRadius: "7px", padding: "9px 16px", fontSize: "12px",
                        fontWeight: 600, cursor: "pointer",
                        opacity: !rejectReason.trim() || actionLoading === r.id ? 0.5 : 1,
                      }}
                    >
                      Confirm
                    </button>
                    <button
                      onClick={() => setRejectId(null)}
                      style={{
                        background: "transparent", color: theme.textMuted,
                        border: `1px solid ${theme.panelBorder}`, borderRadius: "7px",
                        padding: "9px 12px", fontSize: "12px", cursor: "pointer",
                      }}
                    >
                      Cancel
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
