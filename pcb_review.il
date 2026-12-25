; Run only against an isolated copy inside an isolated HOME/TEMP/TMP worker.
; REVIEW_FRAME makes all films share bounds.

procedure(siNormPath(p)
  let((s)
    s = p
    when(stringp(s)
      rexCompile("\\\\")
      s = rexReplace(s "/" 0)
      while(strlen(s) > 1 && substring(s strlen(s) 1) == "/"
        s = substring(s 1 strlen(s) - 1)
      )
      s = lowerCase(s)
    )
    s
  )
)

procedure(siWriteReceipt(filePath status errMsg actualPid actualDrawing actualHome outBrd)
  let((rp)
    rp = outfile(filePath "w")
    when(rp
      fprintf(rp "status=%s\n" status)
      fprintf(rp "pid=%s\n" actualPid)
      fprintf(rp "drawing=%s\n" actualDrawing)
      fprintf(rp "home=%s\n" actualHome)
      fprintf(rp "out_brd=%s\n" outBrd)
      when(errMsg
        fprintf(rp "error=%s\n" errMsg)
      )
      close(rp)
    )
  )
)

procedure(siReadFirstLine(filePath)
  let((fp line)
    line = ""
    when(isFile(filePath)
      fp = infile(filePath)
      when(fp
        gets(line fp)
        close(fp)
      )
    )
    when(stringp(line)
      rexCompile("[\r\n \t]+")
      line = rexReplace(line "" 0)
    )
    line
  )
)

procedure(siReviewFilm(name layers)
  let((existing)
    existing = setof(layer layers axlIsLayer(layer))
    unless(axlFilmCreate(name ?layers existing ?domains list("pdf") ?mirrored nil
                        ?undefineLineWidth 0.1)
      error("Cannot create review film %s" name)
    )
  )
)

procedure(siCleanField(val)
  let((s)
    cond(
      (val == nil s = "")
      (val == t s = "t")
      (stringp(val) s = val)
      (symbolp(val) s = get_string(val))
      (fixp(val) s = sprintf(nil "%d" val))
      (floatp(val) s = sprintf(nil "%.8g" val))
      (t s = sprintf(nil "%L" val))
    )
    rexCompile("[\t\r\n]+")
    rexReplace(s " " 0)
  )
)

procedure(siJoinStrings(items)
  let((parts)
    parts = nil
    foreach(item items
      when(item != nil
        parts = cons(siCleanField(item) parts)
      )
    )
    buildString(reverse(parts) ",")
  )
)

procedure(siEmitProps(port tag objName propObj)
  let((plist k v)
    when(propObj
      plist = propObj->??
      while(plist && cdr(plist)
        k = car(plist)
        v = cadr(plist)
        fprintf(port "%s\t%s\t%s\t%s\n"
          tag siCleanField(objName) siCleanField(k) siCleanField(v))
        plist = cddr(plist)
      )
    )
  )
)

procedure(siEmitGroupCollection(port tag propTag items)
  let((mems)
    when(items
      foreach(item items
        mems = nil
        when(item->groupMembers
          foreach(m item->groupMembers
            when(m && m->name
              mems = cons(m->name mems)
            )
          )
        )
        fprintf(port "%s\t%s\t%s\n"
          tag siCleanField(item->name) siJoinStrings(reverse(mems)))
        siEmitProps(port propTag item->name item->prop)
      )
    )
  )
)

procedure(siExportConstraints(design filePath)
  let((cp units layers modeFn res vals csets viaRes ecsets tblList regName
       dpName ecsetName xnetName chkList flVal ecVal
       p1 p2 cx cy seg)
    cp = outfile(filePath "w")
    unless(cp
      error("Cannot open constraints output file %s" filePath)
    )
    units = axlDBGetDesignUnits()
    layers = axlSubclassRoute()
    fprintf(cp "units\t%s\t%s\n" siCleanField(car(units)) siCleanField(cadr(units)))
    fprintf(cp "layers\t%s\n" siJoinStrings(layers))

    fprintf(cp "global_option\tpin_delay_enabled\t%s\n" siCleanField(car(errset(axlCNSGetPinDelayEnabled()))))
    fprintf(cp "global_option\tpin_delay_pvf\t%s\n" siCleanField(car(errset(axlCNSGetPinDelayPVF()))))
    fprintf(cp "global_option\tvia_z_enabled\t%s\n" siCleanField(car(errset(axlCNSGetViaZEnabled()))))
    fprintf(cp "global_option\tvia_z_pvf\t%s\n" siCleanField(car(errset(axlCNSGetViaZPVF()))))
    fprintf(cp "global_option\tsame_net_xtalk_enabled\t%s\n" siCleanField(car(errset(axlCNSGetSameNetXtalkEnabled()))))

    when(design->prop
      let((plist k v)
        plist = design->prop->??
        while(plist && cdr(plist)
          k = car(plist)
          v = cadr(plist)
          fprintf(cp "design_prop\t%s\t%s\n" siCleanField(k) siCleanField(v))
          plist = cddr(plist)
        )
      )
    )

    foreach(pair list(
        list("physical" 'axlCNSPhysicalModeGet)
        list("spacing" 'axlCNSSpacingModeGet)
        list("sameNet" 'axlCNSSameNetModeGet)
        list("electrical" 'axlCNSEcsetModeGet)
        list("design" 'axlCNSDesignModeGet))
      modeFn = cadr(pair)
      res = errset(funcall(modeFn 'all))
      when(res && car(res)
        foreach(entry car(res)
          fprintf(cp "mode\t%s\t%s\t%s\n"
            car(pair) siCleanField(car(entry)) siCleanField(cadr(entry)))
          when(car(pair) == "design"
            vals = errset(axlCNSDesignValueGet(car(entry)))
            when(vals && car(vals) != nil
              fprintf(cp "design_value\t%s\t%s\n"
                siCleanField(car(entry)) siCleanField(car(vals)))
            )
          )
        )
      )
    )

    ; Physical CSets
    csets = car(errset(axlCnsList('physical)))
    foreach(cset csets
      viaRes = car(errset(axlCnsGetViaList(cset)))
      fprintf(cp "cset_via\t%s\t%s\n" siCleanField(cset) siJoinStrings(viaRes))
      foreach(layer layers
        res = errset(axlCNSGetPhysical(cset layer nil))
        when(res && car(res)
          foreach(entry car(res)
            fprintf(cp "cset_physical\t%s\t%s\t%s\t%s\n"
              siCleanField(cset) siCleanField(layer)
              siCleanField(car(entry)) siCleanField(cadr(entry)))
          )
        )
      )
    )

    ; Spacing CSets
    csets = car(errset(axlCnsList('spacing)))
    foreach(cset csets
      foreach(layer layers
        res = errset(axlCNSGetSpacing(cset layer nil))
        when(res && car(res)
          foreach(entry car(res)
            fprintf(cp "cset_spacing\t%s\t%s\t%s\t%s\n"
              siCleanField(cset) siCleanField(layer)
              siCleanField(car(entry)) siCleanField(cadr(entry)))
          )
        )
      )
    )

    ; Same-Net Spacing CSets
    csets = car(errset(axlCnsList('sameNet)))
    foreach(cset csets
      foreach(layer layers
        res = errset(axlCNSGetSameNet(cset layer nil))
        when(res && car(res)
          foreach(entry car(res)
            fprintf(cp "cset_samenet\t%s\t%s\t%s\t%s\n"
              siCleanField(cset) siCleanField(layer)
              siCleanField(car(entry)) siCleanField(cadr(entry)))
          )
        )
      )
    )

    ; Electrical CSets
    ecsets = design->ecsets
    foreach(ecset ecsets
      fprintf(cp "ecset\t%s\n" siCleanField(ecset->name))
      res = errset(axlCNSEcsetValueGet(ecset 'all t))
      when(res && car(res)
        foreach(entry car(res)
          fprintf(cp "ecset_value\t%s\t%s\t%s\n"
            siCleanField(ecset->name) siCleanField(car(entry)) siCleanField(cadr(entry)))
        )
      )
      siEmitProps(cp "ecset_prop" ecset->name ecset->prop)
    )

    ; Group collections
    siEmitGroupCollection(cp "diffpair" "diffpair_prop" design->diffpair)
    siEmitGroupCollection(cp "matchgroup" "matchgroup_prop" design->matchgroup)
    when(design->netclass
      foreach(nc design->netclass
        let((mems)
          mems = nil
          when(nc->groupMembers
            foreach(m nc->groupMembers
              when(m && m->name
                mems = cons(m->name mems)
              )
            )
          )
          fprintf(cp "netclass\t%s\t%s\t%s\n"
            siCleanField(nc->name) siCleanField(nc->type) siJoinStrings(reverse(mems)))
          siEmitProps(cp "netclass_prop" nc->name nc->prop)
        )
      )
    )
    siEmitGroupCollection(cp "netgroup" "netgroup_prop" design->netGroup)
    siEmitGroupCollection(cp "bus" "bus_prop" design->bus)
    when(design->xnet
      foreach(xn design->xnet
        let((mems)
          mems = nil
          when(xn->nets
            foreach(m xn->nets
              when(m && m->name
                mems = cons(m->name mems)
              )
            )
          )
          fprintf(cp "xnet\t%s\t%s\n" siCleanField(xn->name) siJoinStrings(reverse(mems)))
          siEmitProps(cp "xnet_prop" xn->name xn->prop)
        )
      )
    )

    ; Regions & class tables
    foreach(tblType list('netclass 'classClass 'classRegion 'classClassRegion)
      tblList = car(errset(axlCnsClassTableFind(tblType)))
      when(tblList
        foreach(tbl tblList
          fprintf(cp "class_table\t%s\t%s\t%s\n"
            siCleanField(tblType) siCleanField(tbl->name) siCleanField(tbl->??))
          siEmitProps(cp "class_table_prop"
            sprintf(nil "%s:%s" siCleanField(tblType) siCleanField(tbl->name)) tbl->prop)
        )
      )
    )
    when(design->groups
      foreach(grp design->groups
        when(grp->type == "REGION"
          regName = grp->name
          let((mems)
            mems = nil
            when(grp->groupMembers
              foreach(m grp->groupMembers
                when(m && m->name
                  mems = cons(m->name mems)
                )
              )
            )
            fprintf(cp "region\t%s\t%s\n" siCleanField(regName) siJoinStrings(reverse(mems)))
          )
          siEmitProps(cp "region_prop" regName grp->prop)
        )
      )
    )

    ; Per-net constraints & exact routing geometry
    chkList = car(errset(axlCNSEcsetModeGet(nil)))
    foreach(net design->nets
      dpName = if(net->diffpair net->diffpair->name "")
      ecsetName = if(net->ecset net->ecset->name "")
      xnetName = if(net->xnet net->xnet->name "")
      fprintf(cp "net_info\t%s\t%s\t%s\t%s\t%d\n"
        siCleanField(net->name) siCleanField(dpName) siCleanField(ecsetName)
        siCleanField(xnetName) length(net->ratsnest))
      siEmitProps(cp "net_prop" net->name net->prop)
      when(chkList
        foreach(chk chkList
          flVal = car(errset(axlCnsNetFlattened(net chk)))
          when(flVal != nil
            fprintf(cp "net_electrical\t%s\tflattened\t%s\t%s\n"
              siCleanField(net->name) siCleanField(chk) siCleanField(flVal))
          )
          ecVal = car(errset(axlNetEcsetValueGet(net chk)))
          when(ecVal != nil
            fprintf(cp "net_electrical\t%s\tecset\t%s\t%s\n"
              siCleanField(net->name) siCleanField(chk) siCleanField(ecVal))
          )
        )
      )
      foreach(branch net->branches
        foreach(obj branch->children
          cond(
            (obj->objType == "path"
              foreach(seg obj->segments
                cond(
                  (seg->objType == "line"
                    p1 = car(seg->startEnd)
                    p2 = cadr(seg->startEnd)
                    fprintf(cp "seg_line\t%s\t%s\t%.6f\t%.6f\t%.6f\t%.6f\t%.6f\n"
                      siCleanField(net->name) siCleanField(seg->layer)
                      float(seg->width)
                      float(xCoord(p1)) float(yCoord(p1))
                      float(xCoord(p2)) float(yCoord(p2)))
                  )
                  (seg->objType == "arc"
                    p1 = car(seg->startEnd)
                    p2 = cadr(seg->startEnd)
                    cx = float(xCoord(seg->xy))
                    cy = float(yCoord(seg->xy))
                    fprintf(cp "seg_arc\t%s\t%s\t%.6f\t%.6f\t%.6f\t%.6f\t%.6f\t%.6f\t%.6f\t%.6f\t%s\n"
                      siCleanField(net->name) siCleanField(seg->layer)
                      float(seg->width)
                      float(xCoord(p1)) float(yCoord(p1))
                      float(xCoord(p2)) float(yCoord(p2))
                      cx cy float(seg->radius) siCleanField(seg->isClockwise))
                  )
                )
              )
            )
            (obj->objType == "via"
              fprintf(cp "via\t%s\t%s\t%s\t%s\t%.6f\t%.6f\t%s\n"
                siCleanField(net->name) siCleanField(obj->name)
                siCleanField(car(obj->startEnd)) siCleanField(cadr(obj->startEnd))
                float(xCoord(obj->xy)) float(yCoord(obj->xy))
                siCleanField(obj->isThrough))
            )
            (obj->objType == "shape"
              fprintf(cp "shape\t%s\t%s\t%s\n"
                siCleanField(net->name) siCleanField(obj->layer)
                if(obj->dynamicGroup "dynamic" "static"))
            )
          )
        )
      )
    )

    fprintf(cp "done\n")
    close(cp)
  )
)

procedure(siReviewBoard()
  let((design port order datum frame box ll ur lowx lowy highx highy dw
       outline top bottom bottomPresent routed routeType i drcUpdate drcCount layer
       expectedPid actualPid actualDrawing actualHome drawingAfter
       normActual normExpected normFormal normHome normExpHome)
    ; === Strict pre-flight isolation gate BEFORE any design modification or save ===
    unless(boundp('siJobPidFile) && boundp('siJobExpectedDrawing) && boundp('siJobExpectedHome) &&
           boundp('siJobFormalRoot) && boundp('siJobOutBrd) && boundp('siJobStatusFile) &&
           boundp('siJobConstraintsFile) && boundp('siJobReceiptFile)
      error("Missing allegro job metadata; refusing to run without isolation contract")
    )

    actualPid = sprintf(nil "%d" ipcGetPid())
    expectedPid = siReadFirstLine(siJobPidFile)
    actualDrawing = axlGetDrawingName()
    actualHome = getShellEnvVar("HOME")
    unless(stringp(actualDrawing) actualDrawing = "")
    unless(stringp(actualHome) actualHome = "")

    normActual = siNormPath(actualDrawing)
    normExpected = siNormPath(siJobExpectedDrawing)
    normFormal = siNormPath(siJobFormalRoot)
    normHome = siNormPath(actualHome)
    normExpHome = siNormPath(siJobExpectedHome)

    when(expectedPid == "" || actualPid != expectedPid
      siWriteReceipt(siJobReceiptFile "FAIL"
        sprintf(nil "PID mismatch: actual=%s expected=%s" actualPid expectedPid)
        actualPid actualDrawing actualHome siJobOutBrd)
      axlOSExit(2)
    )
    when(normActual != normExpected
      siWriteReceipt(siJobReceiptFile "FAIL"
        sprintf(nil "Drawing path mismatch: actual=%s expected=%s" actualDrawing siJobExpectedDrawing)
        actualPid actualDrawing actualHome siJobOutBrd)
      axlOSExit(2)
    )
    when(strlen(normFormal) > 0 && strncmp(normActual normFormal strlen(normFormal)) == 0
      siWriteReceipt(siJobReceiptFile "FAIL"
        sprintf(nil "Refusing to operate inside formal project root: %s" actualDrawing)
        actualPid actualDrawing actualHome siJobOutBrd)
      axlOSExit(2)
    )
    when(normHome != normExpHome
      siWriteReceipt(siJobReceiptFile "FAIL"
        sprintf(nil "HOME isolation mismatch: actual=%s expected=%s" actualHome siJobExpectedHome)
        actualPid actualDrawing actualHome siJobOutBrd)
      axlOSExit(2)
    )
    when(isFile(siJobOutBrd)
      siWriteReceipt(siJobReceiptFile "FAIL"
        sprintf(nil "Output BRD already exists: %s" siJobOutBrd)
        actualPid actualDrawing actualHome siJobOutBrd)
      axlOSExit(2)
    )

    ; === All isolation checks passed; perform read/film export on staged copy ===
    design = axlDBGetDesign()
    port = outfile(siJobStatusFile "w")
    order = axlGetParam("paramLayerGroup:ETCH")->groupMembers
    fprintf(port "units\t%L\n" axlDBGetDesignUnits())

    drcUpdate = axlDRCUpdate(t)
    drcCount = axlDRCGetCount()
    fprintf(port "drc\t%L\t%L\n" drcUpdate drcCount)
    foreach(marker design->drcs
      fprintf(port "marker\t%L\t%L\t%L\n" marker->name marker->layer marker->xy)
    )
    foreach(net design->nets
      fprintf(port "net\t%s\t%d\n" net->name length(net->ratsnest))
      foreach(branch net->branches
        foreach(obj branch->children
          routeType = obj->objType
          when(member(routeType list("path" "cline" "via" "shape"))
            routed = t
            fprintf(port "route\t%s\t%s\t%L\t%L\n"
              net->name routeType obj->layer obj->bBox)
          )
        )
      )
    )
    foreach(comp design->components
      when(comp->symbol && comp->symbol->isMirrored bottomPresent = t)
    )

    frame = "BOARD GEOMETRY/SI_REVIEW_FRAME"
    unless(axlIsLayer(frame) axlLayerCreateNonConductor(frame))
    box = design->bBox
    ll = car(box)
    ur = cadr(box)
    lowx = xCoord(ll)
    lowy = yCoord(ll)
    highx = xCoord(ur)
    highy = yCoord(ur)
    dw = (highx - lowx) / 80.0
    unless(axlDBCreateLine(list(ll (lowx + dw):lowy) 0 frame)
      error("Cannot create lower registration mark")
    )
    axlDBCreateLine(list(ll lowx:(lowy + dw)) 0 frame)
    unless(axlDBCreateLine(list(ur (highx - dw):highy) 0 frame)
      error("Cannot create upper registration mark")
    )
    axlDBCreateLine(list(ur highx:(highy - dw)) 0 frame)
    fprintf(port "frame\t%.8f\t%.8f\t%.8f\t%.8f\n" lowx lowy highx highy)

    outline = list(frame "BOARD GEOMETRY/DESIGN_OUTLINE" "BOARD GEOMETRY/OUTLINE"
      "BOARD GEOMETRY/CUTOUT" "BOARD GEOMETRY/NCROUTE_PATH" "BOARD GEOMETRY/DRILL_FIGURE")
    top = list("PACKAGE GEOMETRY/ASSEMBLY_TOP" "PACKAGE GEOMETRY/SILKSCREEN_TOP"
      "REF DES/ASSEMBLY_TOP" "REF DES/SILKSCREEN_TOP" "PIN/TOP" "VIA CLASS/TOP")
    bottom = list("PACKAGE GEOMETRY/ASSEMBLY_BOTTOM" "PACKAGE GEOMETRY/SILKSCREEN_BOTTOM"
      "REF DES/ASSEMBLY_BOTTOM" "REF DES/SILKSCREEN_BOTTOM" "PIN/BOTTOM" "VIA CLASS/BOTTOM")
    siReviewFilm("REVIEW_TOP" append(outline top))
    fprintf(port "film\tREVIEW_TOP\tlayout-top\n")
    when(bottomPresent
      siReviewFilm("REVIEW_BOTTOM" append(outline bottom))
      fprintf(port "film\tREVIEW_BOTTOM\tlayout-bottom\n")
    )
    i = 0
    foreach(layer order
      i = i + 1
      fprintf(port "layer\t%d\t%s\n" i layer)
      when(routed
        datum = sprintf(nil "REVIEW_CU_%d" i)
        siReviewFilm(datum append(outline list(strcat("ETCH/" layer)
          strcat("PIN/" layer) strcat("VIA CLASS/" layer))))
        fprintf(port "copper\t%s\t%d\t%s\n" datum i layer)
      )
    )
    fprintf(port "done\n")
    close(port)

    siExportConstraints(design siJobConstraintsFile)

    ; Use ?writeModel t so the active drawing name is never switched, ?noMru t and ?noConfirm t.
    unless(axlSaveDesign(?design siJobOutBrd ?noMru t ?noConfirm t ?writeModel t)
      siWriteReceipt(siJobReceiptFile "FAIL" "axlSaveDesign failed"
        actualPid actualDrawing actualHome siJobOutBrd)
      axlOSExit(3)
    )

    drawingAfter = axlGetDrawingName()
    when(siNormPath(drawingAfter) != normExpected
      siWriteReceipt(siJobReceiptFile "FAIL"
        sprintf(nil "Active drawing changed after save: %s" drawingAfter)
        actualPid drawingAfter actualHome siJobOutBrd)
      axlOSExit(3)
    )

    siWriteReceipt(siJobReceiptFile "OK" nil actualPid actualDrawing actualHome siJobOutBrd)
  )
)

siReviewBoard()
