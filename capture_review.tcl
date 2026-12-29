# Capture PDF export. The caller supplies an isolated working project.
proc siReviewPdf {folder workDesign workProject ghostscript printer} {
    if {![file isfile $workDesign] || ![file isfile $ghostscript]} {
        error "Staged design or Ghostscript is missing."
    }
    if {![capIsPrinterDriverAvailable $printer]} {
        error "PostScript printer is unavailable: $printer"
    }
    set active [siReviewOpen $workDesign $workProject]
    package require capPdfUtil
    set design [GetActivePMDesign]
    set state [DboState]
    set name [DboTclHelper_sMakeCString]
    set pages {}
    set firstPage {}
    set views [$design NewViewsIter $state $::IterDefs_SCHEMATICS]
    while {[set view [$views NextView $state]] ne "NULL"} {
        set schematic [DboViewToDboSchematic $view]
        $schematic GetName $name
        set schematicName [DboTclHelper_sGetConstCharPtr $name]
        set iterator [$schematic NewPagesIter $state]
        while {[set page [$iterator NextPage $state]] ne "NULL"} {
            $page GetName $name
            set pageName [DboTclHelper_sGetConstCharPtr $name]
            if {[llength $pages] == 0} {set firstPage [list $schematicName $pageName]}
            lappend pages "$schematicName/$pageName"
        }
        delete_DboSchematicPagesIter $iterator
    }
    delete_DboLibViewsIter $views
    $state -delete
    if {[llength $pages] == 0} {error "Capture found no schematic pages."}

    # 17.4 can create an empty CapOutput.ps if the worker has only its Project Manager open.
    ui::PMActivate $workProject
    SelectPMItem "./[file tail $workDesign]"
    OPage {*}$firstPage
    update idletasks
    ::capPdfUtil::setOptionValues
    set pdf [file join $folder schematic.pdf]
    set receipt [file join $folder pdf-complete.txt]
    file delete -force $receipt $pdf
    set savedVariables {}
    foreach name {mPSToPDFConverterCommand mRemoveTempFiles mIsCreatePropertiesPdfFile} {
        set variable ::capPdfUtil::$name
        if {[info exists $variable]} {dict set savedVariables $name [set $variable]}
    }
    set savedOptions {}
    set options [list PostscriptDriver $printer InstMode True LandscapeOrientation True \
                      CreateNetBookMarks False CreateRefdesBookMarks False CreatePropertiesPdfFile False PaperSize 0]
    foreach {option value} $options {
        dict set savedOptions $option [CapPdfGetOption $option]
        CapPdfSetOption $option $value
    }
    set ::capPdfUtil::mPSToPDFConverterCommand [concat \
        [list $ghostscript -q -dSAFER -dBATCH -dNOPAUSE -sDEVICE=pdfwrite] \
        {"-sOutputFile=$::capPdfUtil::mPdfFilePath" "$::capPdfUtil::mPSFilePath"}]
    set ::capPdfUtil::mIsCreatePropertiesPdfFile 0
    set ::capPdfUtil::mRemoveTempFiles 1
    try {
        siReviewProgress "printing complete schematic"
        CapPdfPrint $folder schematic.pdf
    } finally {
        foreach name {mPSToPDFConverterCommand mRemoveTempFiles mIsCreatePropertiesPdfFile} {
            if {[dict exists $savedVariables $name]} {
                set ::capPdfUtil::$name [dict get $savedVariables $name]
            } else {
                unset -nocomplain ::capPdfUtil::$name
            }
        }
        dict for {option value} $savedOptions {CapPdfSetOption $option $value}
    }
    if {![file isfile $pdf] || [file size $pdf] < 100} {error "Capture did not produce the PDF."}
    set out [open [file join $folder pages.tsv] w]
    fconfigure $out -encoding utf-8
    puts $out [join $pages "\n"]
    close $out
    set out [open "${receipt}.tmp" w]
    puts $out "Capture CapPdfPrint"
    puts $out $active
    close $out
    file rename -force "${receipt}.tmp" $receipt
    puts "Exported [llength $pages] schematic pages to $pdf"
}

proc siReviewOpen {workDesign workProject} {
    set existing [GetActivePMDesign]
    if {$existing ne "NULL"} {
        set name [DboTclHelper_sMakeCString]
        $existing GetName $name
        set active [file normalize [DboTclHelper_sGetConstCharPtr $name]]
        if {[string equal -nocase $active [file normalize $workDesign]]} {
            return $active
        }
    }
    siReviewProgress "opening staged project"
    Open $workProject
    set design [GetActivePMDesign]
    if {$design eq "NULL"} {error "Could not open the staged design."}
    set name [DboTclHelper_sMakeCString]
    $design GetName $name
    set active [file normalize [DboTclHelper_sGetConstCharPtr $name]]
    if {![string equal -nocase $active [file normalize $workDesign]]} {
        error "Active design is not the requested working copy: $active"
    }
    return $active
}
