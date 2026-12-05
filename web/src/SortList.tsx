import { useState } from "react";
import { Icon } from "./icons";
import { Button, filename } from "./ui";

export function SortList({
  items,
  onChange,
  disabled,
  label,
}: {
  items: string[];
  onChange: (items: string[]) => void;
  disabled?: boolean;
  label: string;
}) {
  const [dragging, setDragging] = useState<number | null>(null);
  function move(from: number, to: number) {
    if (disabled || from === to || to < 0 || to >= items.length) return;
    const next = [...items];
    const [item] = next.splice(from, 1);
    next.splice(to, 0, item);
    onChange(next);
  }
  return (
    <ol className="sort-list" aria-label={label}>
      {items.map((path, index) => (
        <li
          key={path}
          draggable={!disabled}
          onDragStart={(event) => {
            setDragging(index);
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", String(index));
          }}
          onDragEnd={() => setDragging(null)}
          onDragOver={(event) => {
            if (dragging !== null) event.preventDefault();
          }}
          onDrop={(event) => {
            event.preventDefault();
            if (dragging !== null) move(dragging, index);
            setDragging(null);
          }}
          className={dragging === index ? "dragging" : ""}
        >
          <span className="sort-number">{index + 1}</span>
          <Icon name="film" size={17} />
          <span className="sort-filename" title={path}>
            {filename(path)}
          </span>
          <Button
            kind="quiet"
            icon="arrowUp"
            aria-label={`上移${filename(path)}`}
            disabled={disabled || index === 0}
            onClick={() => move(index, index - 1)}
          />
          <Button
            kind="quiet"
            icon="arrowDown"
            aria-label={`下移${filename(path)}`}
            disabled={disabled || index === items.length - 1}
            onClick={() => move(index, index + 1)}
          />
        </li>
      ))}
    </ol>
  );
}
