import React, { useCallback, useEffect, useState } from "react";
import { ApiError, apiClient } from "../api/client";
import type { TodayUpcomingResponse } from "../types/api";

interface TodayUpcomingViewProps {
  onComposeForPersonId: (personId: string, occasionType?: string) => void;
  onLogTouchpointForPersonId: (personId: string) => void;
  onOpenPerson: (personId: string) => void;
}

export const TodayUpcomingView: React.FC<TodayUpcomingViewProps> = ({
  onComposeForPersonId,
  onLogTouchpointForPersonId,
  onOpenPerson,
}) => {
  const [lookaheadDays, setLookaheadDays] = useState(30);
  const [asOfDate, setAsOfDate] = useState("");
  const [showOverdueOnly, setShowOverdueOnly] = useState(false);
  const [overdueCircleFilter, setOverdueCircleFilter] = useState("");
  const [data, setData] = useState<TodayUpcomingResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const loadTodayUpcoming = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.getTodayUpcoming({
        days: lookaheadDays,
        as_of: asOfDate.trim() || undefined,
      });
      setData(res);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.friendlyMessage
          : "Failed to load Today & Upcoming reminders.",
      );
    } finally {
      setLoading(false);
    }
  }, [lookaheadDays, asOfDate]);

  useEffect(() => {
    void loadTodayUpcoming();
  }, [loadTodayUpcoming]);

  const overdueCircles = data
    ? Array.from(new Set(data.overdue_contacts.map((c) => c.circle).filter(Boolean))).sort()
    : [];

  const filteredOverdue = (data?.overdue_contacts || []).filter(
    (item) => !overdueCircleFilter || item.circle === overdueCircleFilter,
  );

  return (
    <section aria-label="Today and upcoming reminders">
      <div className="card" style={{ marginBottom: "0.9rem" }}>
        <div className="section-head">
          <div>
            <h2 className="section-title">Today &amp; Upcoming</h2>
            <p className="muted">
              Track birthdays, anniversaries, follow-up dates, and overdue keep-in-touch cadences.
            </p>
          </div>
          <div className="btn-row">
            {[7, 14, 30, 60, 90].map((d) => (
              <button
                key={d}
                type="button"
                className={`btn btn-sm ${lookaheadDays === d ? "btn-primary" : ""}`}
                onClick={() => setLookaheadDays(d)}
              >
                {d}d
              </button>
            ))}
          </div>
        </div>

        <div className="form-grid">
          <div className="field">
            <label htmlFor="lookaheadDaysInput">Lookahead window (days)</label>
            <input
              id="lookaheadDaysInput"
              type="number"
              min={0}
              max={366}
              value={lookaheadDays}
              onChange={(e) => {
                const n = Number.parseInt(e.target.value, 10);
                setLookaheadDays(Number.isFinite(n) ? Math.max(0, Math.min(366, n)) : 30);
              }}
            />
          </div>
          <div className="field">
            <label htmlFor="asOfDateInput">Reference date (optional YYYY-MM-DD)</label>
            <input
              id="asOfDateInput"
              type="date"
              value={asOfDate}
              onChange={(e) => setAsOfDate(e.target.value)}
            />
          </div>
          <div className="field">
            <label htmlFor="overdueCircleFilterSelect">Overdue circle filter</label>
            <select
              id="overdueCircleFilterSelect"
              value={overdueCircleFilter}
              onChange={(e) => setOverdueCircleFilter(e.target.value)}
            >
              <option value="">All circles</option>
              {overdueCircles.map((c) => (
                <option key={c} value={c}>
                  {c}
                </option>
              ))}
            </select>
          </div>
          <div className="field" style={{ justifyContent: "flex-end" }}>
            <label className="field-inline">
              <input
                id="overdueOnlyToggle"
                type="checkbox"
                checked={showOverdueOnly}
                onChange={(e) => setShowOverdueOnly(e.target.checked)}
              />
              Focus on overdue cadence only
            </label>
          </div>
        </div>
      </div>

      {loading && !data ? (
        <div className="loading-state" role="status">
          Loading upcoming occasions and cadence status...
        </div>
      ) : error ? (
        <div className="error-state" role="alert">
          <p>{error}</p>
          <button
            type="button"
            className="btn btn-sm"
            style={{ marginTop: "0.5rem" }}
            onClick={() => void loadTodayUpcoming()}
          >
            Retry
          </button>
        </div>
      ) : data ? (
        <>
          <div className="stat-grid">
            <div className="stat-box">
              <div className="stat-value" id="statTodayCount">
                {data.today.length}
              </div>
              <div className="stat-label">Occasions today ({data.as_of})</div>
            </div>
            <div className="stat-box">
              <div className="stat-value" id="statUpcomingCount">
                {data.upcoming_occasions.length}
              </div>
              <div className="stat-label">Upcoming within {data.lookahead_days} days</div>
            </div>
            <div className="stat-box">
              <div className="stat-value" id="statOverdueCount">
                {filteredOverdue.length}
              </div>
              <div className="stat-label">Overdue keep-in-touch contacts</div>
            </div>
          </div>

          {!showOverdueOnly ? (
            <div className="card" style={{ marginBottom: "0.9rem" }}>
              <div className="section-head">
                <h3 className="section-title">
                  Upcoming Occasions ({data.upcoming_occasions.length})
                </h3>
              </div>
              {data.upcoming_occasions.length === 0 ? (
                <div className="empty-state">
                  No occasions scheduled within the next {data.lookahead_days} days.
                </div>
              ) : (
                <table className="data-table" id="upcomingOccasionsTable">
                  <thead>
                    <tr>
                      <th>Contact</th>
                      <th>Occasion</th>
                      <th>Date</th>
                      <th>Countdown</th>
                      <th>Actions</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.upcoming_occasions.map((item) => (
                      <tr key={item.id} data-occasion-id={item.id}>
                        <td>
                          <button
                            type="button"
                            className="btn btn-sm"
                            onClick={() => onOpenPerson(item.person_id)}
                          >
                            {item.person_name}
                          </button>
                        </td>
                        <td>
                          <span className="pill pill-info">{item.occasion_type}</span>{" "}
                          {item.label}
                        </td>
                        <td>{item.next_date}</td>
                        <td>
                          {item.is_today ? (
                            <span className="pill pill-ok">Today</span>
                          ) : (
                            <span>In {item.days_until} days</span>
                          )}
                        </td>
                        <td className="btn-row">
                          <button
                            type="button"
                            className="btn btn-primary btn-sm"
                            onClick={() =>
                              onComposeForPersonId(item.person_id, item.occasion_type)
                            }
                          >
                            Compose Card
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          ) : null}

          <div className="card">
            <div className="section-head">
              <h3 className="section-title">
                Overdue Keep-in-Touch Contacts ({filteredOverdue.length})
              </h3>
            </div>
            {filteredOverdue.length === 0 ? (
              <div className="empty-state">
                All contacts with keep-in-touch cadences are within their target interval.
              </div>
            ) : (
              <table className="data-table" id="overdueContactsTable">
                <thead>
                  <tr>
                    <th>Contact</th>
                    <th>Circle</th>
                    <th>Cadence</th>
                    <th>Last Contacted</th>
                    <th>Status</th>
                    <th>Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredOverdue.map((item) => (
                    <tr key={item.person_id} data-overdue-person-id={item.person_id}>
                      <td>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onOpenPerson(item.person_id)}
                        >
                          {item.person_name}
                        </button>
                      </td>
                      <td>{item.circle || "-"}</td>
                      <td>Every {item.keep_in_touch_days}d</td>
                      <td>
                        {item.last_contacted_at
                          ? `${item.last_contacted_at.slice(0, 10)} (${item.days_since_contact}d ago)`
                          : "Never contacted"}
                      </td>
                      <td>
                        <span className="pill pill-warn">
                          {item.last_contacted_at
                            ? `${item.days_overdue}d overdue`
                            : "Due now"}
                        </span>
                      </td>
                      <td className="btn-row">
                        <button
                          type="button"
                          className="btn btn-primary btn-sm"
                          onClick={() => onComposeForPersonId(item.person_id, "personal")}
                        >
                          Compose Card
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onLogTouchpointForPersonId(item.person_id)}
                        >
                          Log Touchpoint
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </>
      ) : null}
    </section>
  );
};
