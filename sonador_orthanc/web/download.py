
''' Provides download views which can be used to proxy data from the Orthanc
    internal API to the DICOMweb API.
'''
from .dcmresource import DicomResourceRedirectView, DicomStudyObjectMixin, DicomSeriesObjectMixin


class DownloadBaseView(DicomResourceRedirectView):
    ''' Download zip archive of series/study. Resolves the DICOM UID and redirects the caller
        to the resource's Orthanc archive endpoint.

        @attr sonador_manager (Sonador Manager instance): Orthanc Sonador mangaer instance
        @attr sessionmaker (SQLAlchemy sessionmaker class): session maker instance to be
            used for creating database connections/sessions.
    '''
    operation = 'download archive for'
    redirect_status_code = 302

    def get_redirect_path(self, obj):
        return obj.filearchive_url

    def get(self, output, uri, request, *args, **kwargs):
        ''' Verify that the object exists and then redirect user to primary Orthanc download endpoint
        '''
        return self.redirect(*args, **kwargs)


class StudyDICOMDownloadView(DicomStudyObjectMixin, DownloadBaseView):
    ''' Download zip archive for a study instance. Part of DICOMweb API within Sonador.
    '''


class SeriesDICOMDownloadView(DicomSeriesObjectMixin, DownloadBaseView):
    ''' Download zip archive for a series instance. Part of DICOMWeb API within Sonador.
    '''
