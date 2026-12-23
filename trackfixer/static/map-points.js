// The marks both maps use, matching their legends (the swatch macro in templates/_macros.html).
// A point's shape says where it is (deleted, still in Dawarich, about to be deleted), a ring around
// it what it does for the trip's times (black: it times it; dashed: you left it out).
const MAP_COLORS = {deleted: '#e8590c', stays: '#1f6fd6', route: '#a3195b', other: '#8a8a84', ink: '#1d1d1b',
                    leftOut: '#6b6b66'};

function phonePointMark(latitude, longitude, {kind, times = false, leftOut = false, renderer = undefined}) {
  const at = [latitude, longitude];
  const shared = {bubblingMouseEvents: false, ...(renderer ? {renderer} : {})};
  const dot = {...shared, stroke: false, fillColor: MAP_COLORS.deleted, fillOpacity: 1};
  const shapes = {
    deleted: {...dot, radius: 5.5},
    doomed: {...shared, radius: 6, color: MAP_COLORS.deleted, weight: 1.5, fillColor: '#fff', fillOpacity: 0.6},
    stays: {...shared, radius: 4, color: MAP_COLORS.stays, weight: 2.5, fillColor: '#fff', fillOpacity: 1},
    unknown: {...shared, radius: 4, color: MAP_COLORS.leftOut, weight: 2.5, fillColor: '#fff', fillOpacity: 1},
  };
  const main = L.circleMarker(at, shapes[kind]);
  const layers = [main];
  const ring = {...shared, radius: 8.5, fill: false, interactive: false};
  if (kind === 'doomed') layers.push(L.circleMarker(at, {...dot, radius: 2.5, interactive: false}));
  if (times) layers.push(L.circleMarker(at, {...ring, color: MAP_COLORS.ink, weight: 2}));
  if (leftOut) layers.push(L.circleMarker(at, {...ring, color: MAP_COLORS.leftOut, weight: 1.5, dashArray: '3 3'}));
  return {main, layer: L.featureGroup(layers)};
}
