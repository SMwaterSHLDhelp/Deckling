import { DropdownItem, PanelSectionRow } from "@decky/ui";

export interface DeckOption {
  data: string;
  label: string;
}

function optionValue(option: unknown): string {
  if (option && typeof option === "object" && "data" in option) {
    return String((option as { data: unknown }).data ?? "");
  }
  return String(option ?? "");
}

/** Steam-native dropdown. Every model and engine picker uses this, never a typed id. */
export function DeckDropdown({
  label,
  value,
  options,
  onChange,
  disabled,
  description,
}: {
  label: string;
  value: string;
  options: DeckOption[];
  onChange: (value: string) => void;
  disabled?: boolean;
  description?: string;
}) {
  const selected = options.some((item) => item.data === value) ? value : options[0]?.data || "";
  if (typeof DropdownItem !== "function") {
    return (
      <PanelSectionRow>
        <label>
          {label}
          <select
            aria-label={label}
            disabled={disabled || options.length === 0}
            value={selected}
            onChange={(event) => onChange(event.target.value)}
            style={{ display: "block", width: "100%", marginTop: "6px", fontSize: "16px", padding: "8px", boxSizing: "border-box" }}
          >
            {options.map((item) => (
              <option key={item.data} value={item.data}>
                {item.label}
              </option>
            ))}
          </select>
        </label>
        {description ? <div style={{ opacity: 0.8, marginTop: "4px" }}>{description}</div> : null}
      </PanelSectionRow>
    );
  }
  return (
    <DropdownItem
      label={label}
      description={description}
      disabled={disabled || options.length === 0}
      rgOptions={options}
      selectedOption={selected}
      onChange={(option) => onChange(optionValue(option))}
    />
  );
}
