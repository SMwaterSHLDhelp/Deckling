import { PanelSectionRow } from "@decky/ui";
import { DeckDropdown } from "./DeckDropdown";
import { DeckRow } from "./DeckRow";

export function ModelPicker({
  label,
  models,
  value,
  onChange,
  onRefresh,
  loading,
  error,
  visionIds,
}: {
  label: string;
  models: string[];
  value: string;
  onChange: (model: string) => void;
  onRefresh: () => void;
  loading: boolean;
  error: string;
  visionIds?: string[];
}) {
  const options = models.map((id) => ({
    data: id,
    label: visionIds?.includes(id) ? `${id} · sees the screen` : id,
  }));
  if (value && !models.includes(value)) {
    options.unshift({
      data: value,
      label: visionIds?.includes(value) ? `${value} · sees the screen` : value,
    });
  }
  let status = "Save the provider, then Refresh models.";
  if (loading) {
    status = "Loading models…";
  } else if (models.length > 0) {
    status = "Pick a model from the list. Vision support is detected automatically.";
  } else if (error) {
    status = "The model list did not load. Refresh, then pick from the dropdown.";
  }
  return (
    <>
      <PanelSectionRow>
        <div style={{ fontSize: "16px" }}>{status}</div>
      </PanelSectionRow>
      {error ? (
        <PanelSectionRow>
          <div style={{ color: "#f2b8b5", whiteSpace: "pre-wrap" }}>{error}</div>
        </PanelSectionRow>
      ) : null}
      <DeckDropdown
        label={label}
        value={value}
        options={options}
        onChange={onChange}
        disabled={loading || options.length === 0}
        description={value && visionIds?.includes(value) ? "This model can see the screen." : undefined}
      />
      <DeckRow layout="below" onClick={onRefresh}>
        {loading ? "Refreshing models…" : "Refresh models"}
      </DeckRow>
    </>
  );
}
