import { inject } from '@angular/core';
import { CanActivateFn, Router } from '@angular/router';
import { ApiService } from './api.service';

export const managerGuard: CanActivateFn = () => {
  const api = inject(ApiService);
  const router = inject(Router);
  if (api.role === 'DRIVER') {
    return router.parseUrl('/driver');
  }
  return true;
};

export const driverGuard: CanActivateFn = () => {
  return true;
};
