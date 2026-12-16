--!nonstrict

local helper = noctalia.pluginDir() .. "/spotify_backend.py"
local SEARCH_TIMEOUT_MS = 40000
local PLAY_TIMEOUT_MS = 60000
local generation = 0
local current = nil

local function shellQuote(value)
  return "'" .. string.gsub(value, "'", "'\"'\"'") .. "'"
end

local command = "python3 " .. shellQuote(helper)

local function failureResult(text, title, subtitle)
  launcher.setResults(text, {
    { id = "error", title = title, subtitle = subtitle, glyph = "alert-triangle" },
  })
end

local function helperFailure(result, action)
  if result.timedOut then
    return "Spotify " .. action .. " timed out", "Check your connection and try again."
  end
  local message = noctalia.json.decode(result.stderr)
  if type(message) == "table" and type(message.title) == "string" and type(message.subtitle) == "string" then
    return message.title, message.subtitle
  end
  return "Spotify " .. action .. " unavailable", "Check that Python 3.11 or newer is installed and try again."
end

-- The host retains stream callbacks until reload. Share one callback rather than
-- closing over every past result set, and distinguish even repeated searches.
local function onCover(line)
  local cover = noctalia.json.decode(line)
  if not current or type(cover) ~= "table" or cover.generation ~= generation or type(cover.icon) ~= "string" then
    return
  end
  for _, row in ipairs(current.rows) do
    if row.id == cover.id then
      row.icon = cover.icon
      launcher.setResults(current.text, current.rows)
      return
    end
  end
end

local function showTracks(text, tracks)
  if #tracks == 0 then
    launcher.setResults(text, {
      {
        id = "empty",
        title = "No Spotify tracks found",
        subtitle = "Try another track, artist, or album.",
        glyph = "search-off",
      },
    })
    return
  end

  local missing = {}
  for _, track in ipairs(tracks) do
    track.glyph = "brand-spotify"
    if track.album_id and track.image_url then
      table.insert(missing, { id = track.id, album_id = track.album_id, image_url = track.image_url })
    end
  end
  launcher.setResults(text, tracks)
  if #missing > 0 then
    current = { text = text, rows = tracks }
    -- Artwork is optional: failed downloads or a busy stream queue leave the
    -- tracks immediately playable with their Spotify glyph.
    noctalia.runStream(command .. " covers " .. generation .. " " .. shellQuote(noctalia.json.encode(missing)), onCover)
  end
end

function onQuery(text)
  generation += 1
  current = nil
  local query = noctalia.string.trim(text)
  if query == "" then
    launcher.setResults(text, {
      {
        id = "hint",
        title = "Search Spotify tracks",
        subtitle = "Enter a track, artist, or album · Try /sp daft punk",
        query = "daft punk",
        glyph = "brand-spotify",
      },
    })
    return
  end

  local request = generation
  local pending = true
  local accepted = noctalia.runAsync(command .. " search " .. shellQuote(query), function(result)
    if generation ~= request then
      return
    end
    pending = false
    if result.timedOut or result.exitCode ~= 0 then
      failureResult(text, helperFailure(result, "search"))
      return
    end
    local tracks = noctalia.json.decode(result.stdout)
    if type(tracks) ~= "table" then
      failureResult(text, "Spotify search unavailable", "Couldn’t read the results. Try again.")
      return
    end
    showTracks(text, tracks)
  end, SEARCH_TIMEOUT_MS)

  if not accepted then
    failureResult(text, "Spotify search unavailable", "The search helper is busy. Try again in a moment.")
    return
  end
  -- Delay only the placeholder, never the request or the results.
  noctalia.runAsync("sleep 0.15", function()
    if pending and generation == request then
      launcher.setResults(text, {
        { id = "loading", title = "Searching Spotify…", subtitle = query, glyph = "loader" },
      })
    end
  end)
end

function onActivate(id)
  if id == "hint" or id == "loading" or id == "empty" or id == "error" then
    return
  end
  if string.match(id, "^[%w]+$") == nil then
    noctalia.notifyError("Invalid Spotify track", "Search again or select another track.")
    return
  end

  local accepted = noctalia.runAsync(command .. " play " .. shellQuote(id), function(result)
    if result.timedOut or result.exitCode ~= 0 then
      noctalia.notifyError(helperFailure(result, "playback"))
    end
  end, PLAY_TIMEOUT_MS)
  if not accepted then
    noctalia.notifyError("Spotify playback unavailable", "The playback helper is busy. Try again in a moment.")
  end
end
