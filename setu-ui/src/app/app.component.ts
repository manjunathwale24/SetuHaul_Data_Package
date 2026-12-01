import { Component } from '@angular/core';
import { CommonModule } from '@angular/common';
import { RouterOutlet, RouterLink, RouterLinkActive, Router } from '@angular/router';

@Component({
  selector: 'app-root',
  standalone: true,
  imports: [CommonModule, RouterOutlet, RouterLink, RouterLinkActive],
  template: `
    <header class="mgr-header" *ngIf="!isDriverRoute()">
      <div class="hdr-inner">
        <div class="brand">SetuHaul <span class="sub">Yard &amp; Dock Control</span></div>
        <nav class="nav">
          <a routerLink="/" routerLinkActive="active" [routerLinkActiveOptions]="{ exact: true }">Operations</a>
          <a routerLink="/uat" routerLinkActive="active">UAT</a>
          <a routerLink="/onboard" routerLinkActive="active">Onboard Warehouse</a>
        </nav>
      </div>
    </header>
    <main [class.mgr-main]="!isDriverRoute()">
      <router-outlet></router-outlet>
    </main>
  `,
  styles: [`
    .mgr-header {
      background: #FFFFFF;
      border-bottom: 1px solid var(--border);
      box-shadow: var(--shadow-sm);
      position: sticky;
      top: 0;
      z-index: 20;
    }
    .hdr-inner {
      max-width: 1280px;
      margin: 0 auto;
      padding: 12px 20px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .brand {
      font-family: 'Space Grotesk', sans-serif;
      font-weight: 700;
      font-size: 19px;
      color: var(--text-primary);
    }
    .brand .sub {
      font-weight: 500;
      font-size: 13px;
      color: var(--text-muted);
      margin-left: 8px;
    }
    .nav { display: flex; gap: 8px; }
    .nav a {
      padding: 6px 12px;
      border-radius: 8px;
      font-weight: 500;
      font-size: 13px;
      color: var(--text-muted);
      transition: all 0.15s ease;
    }
    .nav a:hover { background: var(--bg-subtle); color: var(--text-primary); }
    .nav a.active { background: #EFF6FF; color: var(--accent); }
    .mgr-main { max-width: 1280px; margin: 0 auto; padding: 20px; }
  `]
})
export class AppComponent {
  constructor(private router: Router) {}
  isDriverRoute(): boolean {
    return this.router.url.startsWith('/driver');
  }
}
