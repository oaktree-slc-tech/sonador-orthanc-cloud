''' Provides resource management views which proxy DICOM-UID addressed management
    operations from the DICOMweb API to the Orthanc internal API.

    DELETE of a study or series is not part of the DICOMweb standard, so these
    endpoints are hung from a "manage" path component: an extension namespace which
    distinguishes them from the standard study/series resource paths and which is
    intended to host future management operations (anonymize, modify) without a
    second naming decision.
'''
from .dcmresource import DicomResourceRedirectView, DicomStudyObjectMixin, DicomSeriesObjectMixin


class ManageBaseView(DicomResourceRedirectView):
    ''' Resource management view which resolves a DICOM UID to a Sonador cache resource
        and redirects the caller to that resource's own Orthanc API URL, where the
        management operation is performed.

        Authorization is enforced outside of this view, by the orthanc-authorization
        plugin consulting the Sonador ACL system, exactly as it is for every other
        DICOMweb route. These views verify resource existence only and deliberately
        carry no permission logic.

        Deliberately defines no get(). dispatch() resolves handlers by method name, so any
        get() added here would make GET .../manage a success rather than a 405, and would
        additionally trigger the head = get aliasing in OrthancBaseView.setup. Without one,
        _allowed_methods() correctly reports ['DELETE', 'OPTIONS'].

        @attr sonador_manager (Sonador Manager instance): Orthanc Sonador manager instance
        @attr sessionmaker (SQLAlchemy sessionmaker class): session maker instance to be
            used for creating database connections/sessions.
        @attr redirect_status_code (int): status code used for the management redirect
    '''
    operation = 'remove'

    # 307 preserves the request method across the redirect. RFC 7231 6.4.3 permits a user
    # agent to rewrite the method to GET on a 302, and browsers do so inconsistently for
    # methods other than GET. A DELETE rewritten to GET lands on the resource view's get()
    # handler and answers 200 with resource JSON having deleted nothing: a silent no-op
    # which reads as success.
    redirect_status_code = 307

    def get_redirect_path(self, obj):
        # resource_url (not filearchive_url) yields studies/{orthanc-id} or series/{orthanc-id},
        # which is the endpoint that implements DELETE.
        return obj.resource_url

    def delete(self, output, uri, request, *args, **kwargs):
        ''' Verify that the object exists and then redirect the caller to the primary
            Orthanc resource endpoint, where the removal is performed.
        '''
        return self.redirect(*args, **kwargs)


class StudyDICOMManageView(DicomStudyObjectMixin, ManageBaseView):
    ''' Management operations for a study instance. Part of the DICOMweb API within Sonador.
    '''


class SeriesDICOMManageView(DicomSeriesObjectMixin, ManageBaseView):
    ''' Management operations for a series instance. Part of the DICOMweb API within Sonador.
    '''
