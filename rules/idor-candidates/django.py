from django.shortcuts import get_object_or_404
from django.urls import path, re_path
from rest_framework import generics, viewsets


def project_detail(request, project_id):
    # ruleid: iscan.django.object-lookup.get-object-or-404
    project = get_object_or_404(Project, pk=project_id)
    return project


async def async_project_detail(request, project_id):
    # ruleid: iscan.django.object-lookup.get-object-or-404
    project = await aget_object_or_404(Project, pk=project_id)
    return project


def invoice_actions(request, invoice_id):
    # ruleid: iscan.django.object-lookup.orm-single-fetch
    invoice = Invoice.objects.get(id=invoice_id)
    # ruleid: iscan.django.object-lookup.orm-single-fetch
    related = Invoice.objects.select_related("account").get(pk=invoice_id)
    # ruleid: iscan.django.object-lookup.orm-single-fetch
    first_item = Invoice.objects.filter(id=invoice_id).first()
    # ruleid: iscan.django.object-lookup.orm-single-fetch
    Invoice.objects.filter(id=invoice_id).delete()
    # ok: iscan.django.object-lookup.orm-single-fetch
    token = request.GET.get("token")
    # ok: iscan.django.object-lookup.orm-single-fetch
    label = {"name": "demo"}.get("name")
    return invoice, related, first_item, token, label


urlpatterns = [
    # ruleid: iscan.django.route.parameterized-path
    path("projects/<int:project_id>/", project_detail),
    # ruleid: iscan.django.route.parameterized-path
    re_path(r"^invoices/(?P<invoice_id>[0-9]+)/$", invoice_actions),
    # ok: iscan.django.route.parameterized-path
    path("health/", health_check),
    # ok: iscan.django.route.parameterized-path
    path("projects/", project_list),
]


# ruleid: iscan.django.drf.object-view
class ProjectViewSet(viewsets.ModelViewSet):
    queryset = Project.objects.all()


# ruleid: iscan.django.drf.object-view
class InvoiceDetailView(generics.RetrieveUpdateDestroyAPIView):
    queryset = Invoice.objects.all()


# ok: iscan.django.drf.object-view
class HealthCheckView(generics.GenericAPIView):
    pass
