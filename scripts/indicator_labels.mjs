// Browser assertions: the reader shows shorter labels than the legacy API rows.
export function indicatorLabel(item) {
  if (item.label === "In the family tree") return "Family tree";
  if (item.label === "Slave") return "Enslaved person";
  if (item.label === "Died as a child") return "Died in childhood";
  return item.label
    .replace(" — documented", "")
    .replace(
      " — inferred from historical first-name usage",
      " (inferred from name)",
    );
}
