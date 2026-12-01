import { Routes } from '@angular/router';
import { OperationsComponent } from './operations/operations.component';
import { UatComponent } from './uat/uat.component';
import { OnboardComponent } from './onboard/onboard.component';
import { DriverPortalComponent } from './driver/driver-portal.component';
import { managerGuard, driverGuard } from './auth.guard';

export const routes: Routes = [
  { path: '', component: OperationsComponent, canActivate: [managerGuard] },
  { path: 'uat', component: UatComponent, canActivate: [managerGuard] },
  { path: 'onboard', component: OnboardComponent, canActivate: [managerGuard] },
  { path: 'driver', component: DriverPortalComponent, canActivate: [driverGuard] },
  { path: '**', redirectTo: '' },
];
