-- Removals are not forwarded from here. The Python plugin receives Orthanc's "deleted" change for
-- every removed patient, study, series and instance, and cleans the resource cache from it. The
-- OnDeleted* handlers that used to call /sonador/internal/<level>/change/<id> cleaned the same
-- resources a second time, from a separate thread and in a different order.


function OnUpdatedPatient(patientId)
	-- Trigger Sonador internal REST endpoint to allow processing of "UPDATE" patient events
	RestApiPut('/sonador/internal/patient/change/' .. patientId, '{}')
end


function OnUpdatedStudy(studyId)
	-- Trigger Sonador internal REST endpoint to allow processing of "UPDATE" study events
	RestApiPut('/sonador/internal/study/change/' .. studyId, '{}')
end


function OnUpdatedSeries(seriesId)
	-- Trigger Sonador internal REST endpoint to allow processing of "UPDATE" series events
	RestApiPut('/sonador/internal/series/change/' .. seriesId, '{}')
end
