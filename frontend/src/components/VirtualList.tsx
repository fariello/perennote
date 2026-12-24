import React, { useEffect, useRef, useState } from "react";

interface VirtualListProps<T> {
  items: readonly T[];
  itemHeight: number;
  height: number;
  overscan?: number;
  selectedIndex?: number;
  ariaLabel: string;
  getKey: (item: T, index: number) => string;
  renderItem: (item: T, index: number) => React.ReactNode;
}

export function VirtualList<T>({
  items,
  itemHeight,
  height,
  overscan = 6,
  selectedIndex = -1,
  ariaLabel,
  getKey,
  renderItem,
}: VirtualListProps<T>): React.ReactElement {
  const viewportRef = useRef<HTMLDivElement | null>(null);
  const [scrollTop, setScrollTop] = useState(0);

  useEffect(() => {
    const el = viewportRef.current;
    if (!el || selectedIndex < 0 || selectedIndex >= items.length) {
      return;
    }
    const itemTop = selectedIndex * itemHeight;
    const itemBottom = itemTop + itemHeight;
    if (itemTop < el.scrollTop) {
      el.scrollTop = itemTop;
    } else if (itemBottom > el.scrollTop + height) {
      el.scrollTop = Math.max(0, itemBottom - height);
    }
  }, [selectedIndex, itemHeight, height, items.length]);

  const totalHeight = items.length * itemHeight;
  const startIndex = Math.max(0, Math.floor(scrollTop / itemHeight) - overscan);
  const visibleCount = Math.ceil(height / itemHeight) + overscan * 2;
  const endIndex = Math.min(items.length, startIndex + visibleCount);

  const visibleSlice: React.ReactNode[] = [];
  for (let i = startIndex; i < endIndex; i += 1) {
    const item = items[i];
    visibleSlice.push(
      <div
        key={getKey(item, i)}
        style={{
          position: "absolute",
          top: i * itemHeight,
          left: 0,
          right: 0,
          height: itemHeight,
        }}
      >
        {renderItem(item, i)}
      </div>,
    );
  }

  return (
    <div
      ref={viewportRef}
      className="virtual-list-viewport"
      style={{ height }}
      role="listbox"
      aria-label={ariaLabel}
      onScroll={(e) => setScrollTop(e.currentTarget.scrollTop)}
    >
      <div style={{ position: "relative", height: totalHeight, width: "100%" }}>
        {visibleSlice}
      </div>
    </div>
  );
}
