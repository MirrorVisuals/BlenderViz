/*
  BlenderViz people export
  ------------------------
  Converts people saved as .max files to FBX, so BlenderViz can add them to "My People".
  Run it once (Scripting > Run Script), pick the folder with your people and an output folder,
  and press Export. Each .max file becomes <name>.fbx plus <name>.textures.json, which tells
  BlenderViz where the texture maps are. Files already exported are skipped, so you can run it
  again after buying more people.

  Batch use (no interface):
    3dsmaxbatch.exe viz_people_export.ms -mxsString src:"D:\People" -mxsString dst:"D:\People_FBX"
    3dsmaxbatch.exe viz_people_export.ms -mxsString file:"D:\People\a.max" -mxsString dst:"D:\Out" -mxsString name:"a"
*/

global bvz_people_export
global bvzPeopleRollout

struct BVZPeopleExport
(
    logLines = #(),

    fn log msg = ( append logLines msg; format "%\n" msg ),

    fn findMap fileName maxFile =
    (
        -- the map as stored, then Max's own map paths, then Maps folders near the .max file
        if fileName == undefined or fileName == "" then return undefined
        if doesFileExist fileName then return fileName
        local full = mapPaths.getFullFilePath (filenameFromPath fileName)
        if full != "" and doesFileExist full then return full
        local dir = getFilenamePath maxFile
        for up = 1 to 3 do
        (
            for sub in #("", "Maps\\", "maps\\", "tex\\", "Texture Maps\\", "textures\\") do
            (
                local cand = dir + sub + (filenameFromPath fileName)
                if doesFileExist cand then return cand
            )
            -- sibling folders one level down (e.g. ..\Humano_Vol02_Casual\Maps)
            for d in getDirectories (dir + "*") do
            (
                for sub in #("Maps\\", "maps\\") do
                (
                    local cand = d + sub + (filenameFromPath fileName)
                    if doesFileExist cand then return cand
                )
            )
            dir = getFilenamePath (trimRight dir "\\")
        )
        undefined
    ),

    fn mapFile m maxFile =
    (
        if m == undefined then return undefined
        local c = classof m
        if c == Bitmaptexture then return (findMap m.filename maxFile)
        local fn_ = undefined
        try (fn_ = m.filename) catch ()
        if fn_ == undefined then try (fn_ = m.HDRIMapName) catch ()
        if fn_ != undefined then return (findMap fn_ maxFile)
        for i = 1 to (getNumSubTexmaps m) do
        (
            local r = mapFile (getSubTexmap m i) maxFile
            if r != undefined then return r
        )
        undefined
    ),

    fn materialMaps mtl maxFile =
    (
        -- #(diffuse, normal) of the first textured sub-material
        local d = undefined
        local n = undefined
        if mtl == undefined then return #(d, n)
        if classof mtl == Multimaterial then
        (
            for s in mtl.materialList where s != undefined do
            (
                local r = materialMaps s maxFile
                if d == undefined then d = r[1]
                if n == undefined then n = r[2]
            )
            return #(d, n)
        )
        for p in #(#texmap_diffuse, #texmapDiffuse, #base_color_map, #diffuseMap) while d == undefined do
            try (d = mapFile (getProperty mtl p) maxFile) catch ()
        for p in #(#texmap_bump, #texmapBump, #bump_map, #bumpMap) while n == undefined do
            try (n = mapFile (getProperty mtl p) maxFile) catch ()
        -- blend, layered and wrapper materials keep the textured material one level down
        if d == undefined then
            for i = 1 to (getNumSubMtls mtl) while d == undefined do
            (
                local r = materialMaps (getSubMtl mtl i) maxFile
                if r[1] != undefined then ( d = r[1]; if n == undefined then n = r[2] )
            )
        -- last resort: any bitmap in the material tree that looks like a colour map
        if d == undefined then
            for i = 1 to (getNumSubTexmaps mtl) while d == undefined do
                d = mapFile (getSubTexmap mtl i) maxFile
        #(d, n)
    ),

    fn jsonString s =
    (
        if s == undefined then return "null"
        local t = substituteString s "\\" "\\\\"
        t = substituteString t "\"" "\\\""
        "\"" + t + "\""
    ),

    fn exportOne maxFile outFile =
    (
        if not (loadMaxFile maxFile quiet:true useFileUnits:true) then return "could not open"
        local geo = for o in geometry where not o.isHiddenInVpt and canConvertTo o Editable_Mesh collect o
        if geo.count == 0 then ( resetMaxFile #noPrompt; return "no geometry" )
        -- textures of the biggest textured object (the body)
        local best = undefined
        local bestFaces = -1
        for o in geo do
        (
            local nf = 0
            try (nf = o.mesh.numfaces) catch ()
            local r = materialMaps o.material maxFile
            if r[1] != undefined and nf > bestFaces then ( best = r; bestFaces = nf )
        )
        local variants = #()
        if best != undefined then
        (
            -- colour variants sit next to the diffuse map: ..._Diffuse01.jpg, ..._Diffuse02.jpg
            local base = getFilenameFile best[1]
            local stem = trimRight base "0123456789"
            if stem != base then
                for f in getFiles ((getFilenamePath best[1]) + stem + "*" + (getFilenameType best[1])) do
                    if (trimRight (getFilenameFile f) "0123456789") == stem then append variants f
        )
        makeDir (getFilenamePath outFile) all:true
        FBXExporterSetParam "ResetExport"
        FBXExporterSetParam "Animation" true
        FBXExporterSetParam "Skin" true
        FBXExporterSetParam "Shape" true
        FBXExporterSetParam "EmbedTextures" false
        FBXExporterSetParam "UpAxis" "Z"
        FBXExporterSetParam "ConvertUnit" "cm"
        FBXExporterSetParam "Cameras" false
        FBXExporterSetParam "Lights" false
        FBXExporterSetParam "ASCII" false
        local ok = exportFile outFile #noPrompt selectedOnly:false using:FBXEXP
        local js = createFile ((getFilenamePath outFile) + (getFilenameFile outFile) + ".textures.json")
        local d = undefined
        local n = undefined
        if best != undefined then ( d = best[1]; n = best[2] )
        format "{\"D\": %, \"N\": %, \"variants\": [" (jsonString d) (jsonString n) to:js
        for i = 1 to variants.count do format "%%" (if i > 1 then ", " else "") (jsonString variants[i]) to:js
        format "], \"source\": %}\n" (jsonString maxFile) to:js
        close js
        resetMaxFile #noPrompt
        if ok then "ok" else "export failed"
    ),

    fn collectFiles dir recursive =
    (
        local files = getFiles (dir + "\\*.max")
        if recursive then
            for d in getDirectories (dir + "\\*") do join files (collectFiles (trimRight d "\\") recursive)
        files
    ),

    fn run src dst recursive:true progressFn: =
    (
        src = trimRight src "\\"
        dst = trimRight dst "\\"
        local files = collectFiles src recursive
        local done = 0
        local skipped = 0
        local failed = 0
        for i = 1 to files.count do
        (
            local f = files[i]
            local rel = substring f (src.count + 2) -1
            local out = dst + "\\" + (getFilenamePath rel) + (getFilenameFile f) + ".fbx"
            local lowName = toLower (getFilenameFile f)
            if matchPattern lowName pattern:"*scene*" or matchPattern lowName pattern:"*catalog*" then
            (
                log ("skip (a scene with many people): " + rel); skipped += 1
            )
            else if doesFileExist out and \
                    ((dotNetClass "System.IO.File").GetLastWriteTime out).Ticks > ((dotNetClass "System.IO.File").GetLastWriteTime f).Ticks then
            (
                skipped += 1
            )
            else
            (
                local r = "error"
                try ( r = exportOne f out ) catch ( r = getCurrentException() )
                log (r + ": " + rel)
                if r == "ok" then done += 1 else failed += 1
            )
            if progressFn != unsupplied then progressFn i files.count
        )
        local ss = stringStream ""
        format "Exported %, skipped %, failed % (of % files)" done skipped failed files.count to:ss
        log (ss as string)
        local lf = createFile (dst + "\\blenderviz_export_log.txt")
        for l in logLines do format "%\n" l to:lf
        close lf
        #(done, skipped, failed)
    )
)

bvz_people_export = BVZPeopleExport()

(
-- batch mode: 3dsmaxbatch ... -mxsString src:"..." -mxsString dst:"..."
local args = maxOps.mxsCmdLineArgs
if args != undefined and args[#file] != undefined then
(
    -- one person, converted when it is first used in BlenderViz
    local f = args[#file]
    local out = (trimRight args[#dst] "\\") + "\\" + args[#name] + ".fbx"
    local r = "error"
    try ( r = bvz_people_export.exportOne f out ) catch ( r = getCurrentException() )
    local lf = createFile (out + ".log")
    format "%\n" r to:lf
    close lf
)
else if args != undefined and args[#src] != undefined then
(
    local rec = true
    if args[#recursive] != undefined then rec = (args[#recursive] != "false")
    local r = bvz_people_export.run args[#src] args[#dst] recursive:rec
    format "BVZ_EXPORT_DONE % % %\n" r[1] r[2] r[3]
)
else
(
    rollout bvzPeopleRollout "BlenderViz people export" width:420
    (
        edittext srcEdit "People:" width:330 across:2
        button srcBtn "..." align:#right
        edittext dstEdit "Output:" width:330 across:2
        button dstBtn "..." align:#right
        checkbox recChk "Include subfolders" checked:true
        progressBar prog height:10
        label info "" align:#left
        button goBtn "Export" width:120
        on srcBtn pressed do ( local p = getSavePath caption:"Folder with people (.max)"; if p != undefined then srcEdit.text = p )
        on dstBtn pressed do ( local p = getSavePath caption:"Output folder for FBX"; if p != undefined then dstEdit.text = p )
        on goBtn pressed do
        (
            if srcEdit.text == "" or dstEdit.text == "" then ( messageBox "Pick both folders first."; return undefined )
            local r = bvz_people_export.run srcEdit.text dstEdit.text recursive:recChk.checked \
                progressFn:(fn p i n = ( bvzPeopleRollout.prog.value = 100.0 * i / n; bvzPeopleRollout.info.text = (i as string) + " / " + (n as string) ))
            info.text = "Exported " + (r[1] as string) + ", skipped " + (r[2] as string) + ", failed " + (r[3] as string)
            messageBox ("Done. Add the output folder to My People in BlenderViz.\n\n" + info.text)
        )
    )
    createDialog bvzPeopleRollout
)
)
