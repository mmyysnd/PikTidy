export const tagGroups = [
  { name: "画面", values: ["UC", "C"] },
  { name: "清晰度", values: ["2160p", "1080p", "720p", "576p", "480p"] },
  { name: "剪辑", values: ["Remux", "Director's Cut"] },
];

export function VersionTags({
  value = [],
  onChange,
  disabled = false,
}: {
  value?: string[];
  onChange: (value: string[]) => void;
  disabled?: boolean;
}) {
  return (
    <div className="version-tags">
      {tagGroups.map((group) => (
        <div className="tag-group" key={group.name}>
          <span>{group.name}</span>
          <div>
            {group.values.map((tag) => (
              <label
                className={`tag-choice ${value.includes(tag) ? "selected" : ""}`}
                key={tag}
              >
                <input
                  type="checkbox"
                  disabled={disabled}
                  checked={value.includes(tag)}
                  onChange={(event) => {
                    const next = value.filter(
                      (item) => !group.values.includes(item),
                    );
                    onChange(
                      event.target.checked
                        ? [...next, tag]
                        : value.filter((item) => item !== tag),
                    );
                  }}
                />
                <span>{tag}</span>
              </label>
            ))}
          </div>
        </div>
      ))}
    </div>
  );
}
