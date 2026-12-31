import React, { useState, useEffect } from 'react';
import { fetchModels } from '../api/client';
import { splitModels } from './inFlight';
import type { ModelInfo } from '../types/api';

// A page can stay open for hours; without a refresh the grid keeps
// showing models that have been removed since.
const REFRESH_MS = 60000;

const AgentBox: React.FC<{ model: ModelInfo }> = ({ model }) => (
  <div className="agent-box">
    <strong>{model.id}</strong>
    <p className="agent-box-desc">{model.description || model.owned_by || 'N/A'}</p>
  </div>
);

const AgentsGrid: React.FC = () => {
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      const res = await fetchModels();
      if (cancelled) return;
      if (res.error) {
        // A failed refresh keeps the last good list on screen.
        setError(res.error);
      } else if (res.data) {
        setModels(res.data.data);
        setLoaded(true);
        setError(null);
      }
    };
    load();
    const interval = setInterval(load, REFRESH_MS);
    return () => {
      cancelled = true;
      clearInterval(interval);
    };
  }, []);

  const { inUse, evalOnly } = splitModels(models);

  return (
    <div className="card">
      <h2>Agent Grid</h2>
      {error && <div className="api-error">{error}</div>}
      <div className="grid grid-3" style={{ marginTop: '12px' }}>
        {inUse.map((m) => (
          <AgentBox key={m.id} model={m} />
        ))}
        {!loaded && !error && <p>Loading agents...</p>}
      </div>
      {evalOnly.length > 0 && (
        <details className="agents-eval-only">
          <summary>{`Only for comparison runs (${evalOnly.length})`}</summary>
          <div className="grid grid-3">
            {evalOnly.map((m) => (
              <AgentBox key={m.id} model={m} />
            ))}
          </div>
        </details>
      )}
    </div>
  );
};

export default AgentsGrid;
