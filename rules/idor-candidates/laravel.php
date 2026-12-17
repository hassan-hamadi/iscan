<?php

use Illuminate\Http\Request;
use Illuminate\Support\Facades\DB;
use Illuminate\Support\Facades\Route;

class ProjectController extends Controller
{
    // ruleid: iscan.laravel.controller.route-model-binding
    public function show(Project $project)
    {
        return $project;
    }

    // ruleid: iscan.laravel.controller.route-model-binding
    public function update(UpdateProjectRequest $request, Project $project)
    {
        return $project;
    }

    // ok: iscan.laravel.controller.route-model-binding
    public function index(Request $request, ProjectService $service)
    {
        return $service->listFor($request->user());
    }

    public function lookup(Request $request, int $id)
    {
        // ruleid: iscan.laravel.object-lookup.eloquent-find
        $project = Project::findOrFail($id);
        // ruleid: iscan.laravel.object-lookup.eloquent-find
        $invoice = Invoice::where('id', $id)->firstOrFail();
        // ruleid: iscan.laravel.object-lookup.eloquent-find
        Invoice::where('id', $id)->delete();
        // ruleid: iscan.laravel.object-lookup.query-builder
        $row = DB::table('invoices')->where('id', $id)->first();
        // ruleid: iscan.laravel.object-lookup.query-builder
        DB::table('invoices')->find($id);
        return [$project, $invoice, $row];
    }
}

class ProjectPolicy
{
    // ok: iscan.laravel.controller.route-model-binding
    public function view(User $user, Project $project)
    {
        return $user->id === $project->user_id;
    }
}

// ruleid: iscan.laravel.route.parameterized-or-resource
Route::get('/projects/{project}', [ProjectController::class, 'show']);

// ruleid: iscan.laravel.route.parameterized-or-resource
Route::delete('/invoices/{id}', [ProjectController::class, 'lookup']);

// ruleid: iscan.laravel.route.parameterized-or-resource
Route::apiResource('projects', ProjectController::class);

// ok: iscan.laravel.route.parameterized-or-resource
Route::get('/health', [ProjectController::class, 'index']);
